import json
from datetime import timedelta

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from app_account.models import User
from app_management.models import Contest, ContestProblem, Problem
from app_oj.models import ContestRank


def _info(qz_prblm_id, is_ac, ac_time=0, error_count=0):
    return {"is_ac": is_ac, "ac_time": ac_time, "error_count": error_count, "qz_prblm_id": qz_prblm_id}


class ContestRankingTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.teacher = User.objects.create_user("teacher", password="pw", is_staff=True)
        self.student = User.objects.create_user("s0", password="pw")
        self.contest = Contest.objects.create(
            title="期中考", is_public=True,
            start_time=now - timedelta(hours=2), end_time=now + timedelta(hours=1),
        )
        self.p1 = Problem.objects.create(title="p1")
        self.p2 = Problem.objects.create(title="p2")
        # 題號在提交後被老師調換過：紀錄裡是 q1/q2，現在應顯示 q2/q1
        ContestProblem.objects.create(contest=self.contest, problem=self.p1, id_prblm_in_contest="q2")
        ContestProblem.objects.create(contest=self.contest, problem=self.p2, id_prblm_in_contest="q1")
        self.client = Client()

    def _url(self, contest=None):
        return reverse("get_contest_ranking", args=[(contest or self.contest).pk])

    def _rank(self, user, accepted, total_time, info):
        return ContestRank.objects.create(
            submitted_by=user, contest=self.contest, accepted_count=accepted,
            submission_count=len(info), total_time=total_time, submission_info=info,
        )

    def _add_students(self, n, start=1):
        for i in range(start, start + n):
            u = User.objects.create_user(f"s{i}", password="pw")
            self._rank(u, 1, 600 + i, {
                str(self.p1.pk): _info("q1", True, 600 + i),
                str(self.p2.pk): _info("q2", False, error_count=2),
            })

    # ---- 權限 ----
    def test_student_can_view_public_started_contest(self):
        self.client.login(username="s0", password="pw")
        self.assertEqual(self.client.get(self._url()).status_code, 200)

    def test_student_cannot_view_non_public_contest(self):
        self.contest.is_public = False
        self.contest.save()
        self.client.login(username="s0", password="pw")
        self.assertRedirects(self.client.get(self._url()), reverse("contest_list"), fetch_redirect_response=False)

    def test_student_cannot_view_contest_not_started(self):
        self.contest.start_time = timezone.now() + timedelta(hours=1)
        self.contest.save()
        self.client.login(username="s0", password="pw")
        self.assertRedirects(self.client.get(self._url()), reverse("contest_list"), fetch_redirect_response=False)

    def test_staff_can_view_non_public_contest(self):
        self.contest.is_public = False
        self.contest.save()
        self.client.login(username="teacher", password="pw")
        self.assertEqual(self.client.get(self._url()).status_code, 200)

    def test_staff_can_view_contest_not_started(self):
        self.contest.start_time = timezone.now() + timedelta(hours=1)
        self.contest.is_public = False
        self.contest.save()
        self.client.login(username="teacher", password="pw")
        self.assertEqual(self.client.get(self._url()).status_code, 200)

    def test_missing_contest_returns_404(self):
        self.client.login(username="s0", password="pw")
        self.assertEqual(self.client.get(reverse("get_contest_ranking", args=[99999])).status_code, 404)

    # ---- 排名內容 ----
    def test_ranking_content(self):
        a = User.objects.create_user("a", password="pw")
        b = User.objects.create_user("b", password="pw")
        c = User.objects.create_user("c", password="pw")
        self._rank(a, 1, 900, {str(self.p1.pk): _info("q1", True, 900)})
        self._rank(b, 2, 1800, {
            str(self.p1.pk): _info("q1", True, 600),
            str(self.p2.pk): _info("q2", True, 1800, 1),
        })
        self._rank(c, 0, 0, {str(self.p2.pk): _info("q2", False, error_count=3)})
        self._rank(self.teacher, 2, 60, {str(self.p1.pk): _info("q1", True, 60)})  # 管理者不列入

        self.client.login(username="s0", password="pw")
        resp = self.client.get(self._url())
        ranks = list(resp.context["contest_ranks"])

        self.assertEqual([r.submitted_by.username for r in ranks], ["b", "a", "c"])
        # 平均時間（分鐘）：b = 1800/60/2 = 15.0、a = 900/60/1 = 15.0、c 未完成維持 0
        self.assertEqual([r.total_time for r in ranks], [15.0, 15.0, 0])
        # 題號換成目前的題號
        self.assertEqual(ranks[0].submission_info[str(self.p1.pk)]["qz_prblm_id"], "q2")
        self.assertEqual(ranks[0].submission_info[str(self.p2.pk)]["qz_prblm_id"], "q1")
        self.assertEqual(json.loads(resp.context["grade_distribution"]), {"2": 1, "1": 1, "0": 1})
        self.assertEqual(json.loads(resp.context["problem_distribution"]), {"q1": 1, "q2": 2})
        # 不會寫回資料庫
        self.assertEqual(ContestRank.objects.get(submitted_by=b).total_time, 1800)

    def test_removed_problem_keeps_recorded_id(self):
        p3 = Problem.objects.create(title="p3")  # 不在競賽題目中（例如之後被移除）
        self._rank(self.student, 1, 120, {str(p3.pk): _info("q3", True, 120)})
        self.client.login(username="s0", password="pw")
        ranks = list(self.client.get(self._url()).context["contest_ranks"])
        self.assertEqual(ranks[0].submission_info[str(p3.pk)]["qz_prblm_id"], "q3")

    # ---- 效能：查詢次數不隨學生人數增加 ----
    def _count_queries(self):
        self.client.login(username="s0", password="pw")
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(self._url()).status_code, 200)
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_students(self):
        self._add_students(3)
        few = self._count_queries()
        self._add_students(30, start=100)
        many = self._count_queries()
        self.assertEqual(few, many)
