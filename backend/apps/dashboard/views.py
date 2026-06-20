from django.contrib.auth.models import User
from django.core.cache import cache
from django.db.models import Count, F, IntegerField, OuterRef, Subquery, Sum, Value,Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import permissions, serializers
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.dashboard.models import Issue, PullRequest
from apps.progress.models import LessonProgress, ExerciseAttempt
from apps.content.models import Lesson


class LeaderboardPagination(PageNumberPagination):
    page_size = 20


class LeaderboardSerializer(serializers.ModelSerializer):
    prs_merged = serializers.IntegerField(read_only=True)
    issues_solved = serializers.IntegerField(read_only=True)
    xp = serializers.IntegerField(read_only=True)

    class Meta:
        model = User
        fields = ("id", "username", "prs_merged", "issues_solved", "xp")


class LeaderboardView(ListAPIView):
    """
    Paginated contributor leaderboard ordered by total XP.
    """
    serializer_class = LeaderboardSerializer
    pagination_class = LeaderboardPagination

    def get_queryset(self):
        lesson_xp = LessonProgress.objects.filter(
            user=OuterRef("pk"),
            completed=True,
        ).values("user").annotate(total=Sum("score")).values("total")

        issues_xp = Issue.objects.filter(
            assigned_to=OuterRef("pk"),
            status=Issue.Status.SOLVED,
        ).values("assigned_to").annotate(total=Sum("points")).values("total")

        prs_merged = PullRequest.objects.filter(
            user=OuterRef("pk"),
            status=PullRequest.Status.MERGED,
        ).values("user").annotate(total=Count("id")).values("total")

        issues_solved = Issue.objects.filter(
            assigned_to=OuterRef("pk"),
            status=Issue.Status.SOLVED,
        ).values("assigned_to").annotate(total=Count("id")).values("total")

        return User.objects.filter(is_staff=False).annotate(
            prs_merged=Coalesce(Subquery(prs_merged, output_field=IntegerField()), Value(0)),
            issues_solved=Coalesce(Subquery(issues_solved, output_field=IntegerField()), Value(0)),
            lesson_xp=Coalesce(Subquery(lesson_xp, output_field=IntegerField()), Value(0)),
            issues_xp=Coalesce(Subquery(issues_xp, output_field=IntegerField()), Value(0)),
        ).annotate(
            xp=F("lesson_xp") + F("issues_xp"),
        ).order_by("-xp", "username", "id")


class AdminDashboardView(APIView):
    """
    API view for Admin Dashboard stats.
    Only users with is_staff=True can access this.
    """
    permission_classes = [permissions.IsAuthenticated, permissions.IsAdminUser]

    def get(self, request):
        cache_key = "dashboard_admin_stats_v2"
        data = cache.get(cache_key)
        
        if data is None:
            # 1. Calculate system-wide stats
            total_issues = Issue.objects.count()
            solved_issues = Issue.objects.filter(status=Issue.Status.SOLVED).count()
            open_issues = Issue.objects.filter(status=Issue.Status.OPEN).count()
            in_progress_issues = Issue.objects.filter(status=Issue.Status.IN_PROGRESS).count()

            total_prs = PullRequest.objects.count()
            merged_prs = PullRequest.objects.filter(status=PullRequest.Status.MERGED).count()
            pending_prs_count = PullRequest.objects.filter(status=PullRequest.Status.OPEN).count()
            closed_prs = PullRequest.objects.filter(status=PullRequest.Status.CLOSED).count()

            active_contributors = User.objects.filter(
                is_staff=False
            ).filter(
                pull_requests__isnull=False
            ).distinct().count()

            system_stats = {
                "total_issues": total_issues,
                "solved_issues": solved_issues,
                "open_issues": open_issues,
                "in_progress_issues": in_progress_issues,
                "total_prs": total_prs,
                "merged_prs": merged_prs,
                "pending_prs": pending_prs_count,
                "closed_prs": closed_prs,
                "active_contributors": active_contributors,
            }

            # 2. Pending PRs queue
            pending_prs_qs = PullRequest.objects.filter(
                status=PullRequest.Status.OPEN
            ).select_related("user", "issue").order_by("-created_at")

            pending_prs = []
            for pr in pending_prs_qs:
                pending_prs.append({
                    "id": pr.id,
                    "title": pr.title,
                    "contributor": pr.user.username,
                    "issue_title": pr.issue.title if pr.issue else "No Issue Link",
                    "created_at": pr.created_at.isoformat(),
                })

            data = {
                "system_stats": system_stats,
                "pending_prs": pending_prs,
            }
            
            # Cache for 5 minutes
            cache.set(cache_key, data, 300)

        return Response(data)


class PublicLandingStatsView(APIView):
    """
    Public API view returning summary stats for the landing page.
    No authentication required.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        cache_key = "dashboard_public_landing_stats"
        data = cache.get(cache_key)

        if data is None:
            total_users = User.objects.filter(is_staff=False).count()
            total_lessons_solved = LessonProgress.objects.filter(completed=True).count()
            total_xp = LessonProgress.objects.filter(completed=True).aggregate(
                total=Sum("score")
            )["total"] or 0

            data = {
                "total_users": total_users,
                "total_lessons_solved": total_lessons_solved,
                "total_xp": total_xp,
            }

            # Cache for 5 minutes
            cache.set(cache_key, data, 300)

        return Response(data)


class ContributorDashboardView(APIView):
    """
    Optimized API view for Contributor Dashboard stats.
    Accessible to any authenticated user.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        cache_key = f"dashboard_contributor_stats_{user.id}"
        data = cache.get(cache_key)

        if data is None:
            # 1. Personal stats (Optimized with Annotate)
            personal_data = User.objects.filter(id=user.id).annotate(
                lesson_xp=Sum('lessonprogress__score', filter=Q(lessonprogress__completed=True)),
                issues_xp=Sum('assigned_issues__points', filter=Q(assigned_issues__status=Issue.Status.SOLVED))
            ).values('lesson_xp', 'issues_xp').first() or {'lesson_xp': 0, 'issues_xp': 0}

            lesson_xp = personal_data['lesson_xp'] or 0
            issues_xp = personal_data['issues_xp'] or 0
            
            issues_solved = Issue.objects.filter(assigned_to=user, status=Issue.Status.SOLVED).count()
            prs_merged = PullRequest.objects.filter(user=user, status=PullRequest.Status.MERGED).count()

            # Rank: Annotate all users with XP once in the database
            all_users_ranked = User.objects.filter(is_staff=False).annotate(
                total_xp=Coalesce(Sum('lessonprogress__score', filter=Q(lessonprogress__completed=True)), 0) + 
                          Coalesce(Sum('assigned_issues__points', filter=Q(assigned_issues__status=Issue.Status.SOLVED)), 0)
            ).order_by('-total_xp')

            rank = 1
            for index, u in enumerate(all_users_ranked):
                if u.id == user.id:
                    rank = index + 1
                    break

            # Streak Calculation
            activity_days = set()
            attempts = ExerciseAttempt.objects.filter(user=user).values_list("created_at", flat=True)
            for dt in attempts: activity_days.add(timezone.localdate(dt))
            progress_entries = LessonProgress.objects.filter(user=user).values_list("updated_at", flat=True)
            for dt in progress_entries: activity_days.add(timezone.localdate(dt))
            
            personal_stats = {
                "issues_solved": issues_solved,
                "prs_merged": prs_merged,
                "total_xp": lesson_xp + issues_xp,
                "streak_days": len(activity_days),
                "rank": rank,
            }

            # 2. Assigned Issues (Optimized)
            assigned_issues = list(Issue.objects.filter(
                assigned_to=user
            ).exclude(status=Issue.Status.SOLVED).values(
                "id", "title", "description", "status", "points", "created_at"
            ))

            # 3. Recent PRs (Optimized)
            recent_prs = list(PullRequest.objects.filter(
                user=user
            ).select_related("issue").values(
                "id", "title", "status", "created_at", "merged_at", issue_title=F("issue__title")
            ).order_by("-created_at")[:10])

            # 4. Progress tracker (Optimized)
            completed_lessons = LessonProgress.objects.filter(user=user, completed=True).count()
            total_lessons = Lesson.objects.count()
            
            data = {
                "personal_stats": personal_stats,
                "assigned_issues": assigned_issues,
                "recent_prs": recent_prs,
                "progress_tracker": {
                    "completed_lessons": completed_lessons,
                    "total_lessons": total_lessons,
                    "completion_percentage": int((completed_lessons / total_lessons) * 100) if total_lessons > 0 else 0,
                },
            }

            cache.set(cache_key, data, 300)

        return Response(data)