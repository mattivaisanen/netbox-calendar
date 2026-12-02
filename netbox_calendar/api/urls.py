from netbox.api.routers import NetBoxRouter

from . import views

router = NetBoxRouter()
router.register('event-types', views.EventTypeViewSet)
router.register('event-roles', views.EventRoleViewSet)
router.register('events', views.EventViewSet)
router.register('event-objects', views.EventObjectViewSet)
router.register('event-people', views.EventPersonViewSet)
router.register('occurrence-changes', views.OccurrenceChangeViewSet)
router.register('event-tasks', views.EventTaskViewSet)
router.register('task-completions', views.TaskCompletionViewSet)

urlpatterns = router.urls
