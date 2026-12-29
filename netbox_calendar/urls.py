from django.urls import include, path
from django.views.generic import RedirectView

from utilities.urls import get_model_urls

from . import views

urlpatterns = [
    # The events list is the main page. The month view and the timeline are
    # other views of it, under its address, so the menu's Events item stays lit.
    path('', RedirectView.as_view(pattern_name='plugins:netbox_calendar:event_list', query_string=True)),
    path('events/month/', views.MonthView.as_view(), name='month'),
    path('events/timeline/', views.TimelineView.as_view(), name='timeline'),
    # Earlier addresses of the month view and the timeline, for bookmarks.
    path('month/', RedirectView.as_view(pattern_name='plugins:netbox_calendar:month', query_string=True)),
    path('timeline/', RedirectView.as_view(pattern_name='plugins:netbox_calendar:timeline', query_string=True)),
    path('feed/', views.MyFeedView.as_view(), name='my_feed'),
    path('feed/<str:token>.ics', views.FeedView.as_view(), name='feed'),
    path('settings/', views.SettingsView.as_view(), name='settings'),
    path('sync/', views.SyncAdminView.as_view(), name='sync_admin'),
    path('sync/<int:pk>/', views.SyncConnectionView.as_view(), name='sync_connection'),
    path('sync/<str:provider>/connect/', views.SyncConnectView.as_view(), name='sync_connect'),
    path('sync/<str:provider>/callback/', views.SyncCallbackView.as_view(), name='sync_callback'),

    path('events/', include(get_model_urls('netbox_calendar', 'event', detail=False))),
    path('events/<int:pk>/', include(get_model_urls('netbox_calendar', 'event'))),
    path('events/target-row/', views.EventTargetRowView.as_view(), name='event_target_row'),
    path('events/person-row/', views.EventPersonRowView.as_view(), name='event_person_row'),
    path('events/task-row/', views.EventTaskRowView.as_view(), name='event_task_row'),
    path('events/task-object-rows/', views.EventTaskObjectRowsView.as_view(), name='event_task_object_rows'),
    path('events/targets-preview/', views.EventTargetsPreviewView.as_view(), name='event_targets_preview'),
    path('events/<int:pk>/link/', views.EventLinkView.as_view(), name='event_link'),
    path('events/<int:pk>/unlink/<int:link_pk>/', views.EventUnlinkView.as_view(), name='event_unlink'),
    path('events/<int:pk>/devices/', views.EventDevicesView.as_view(), name='event_devices'),
    path('events/<int:pk>/vms/', views.EventVMsView.as_view(), name='event_vms'),
    path('events/<int:pk>/interfaces/', views.EventInterfacesView.as_view(), name='event_interfaces'),
    path('events/<int:pk>/affected/export/', views.EventAffectedExportView.as_view(), name='event_affected_export'),
    path('events/<int:pk>/live/', views.EventLiveView.as_view(), name='event_live'),
    path('events/<int:pk>/other/', views.EventOtherAffectedView.as_view(), name='event_other_affected'),
    path('events/<int:pk>/people/add/', views.EventPeopleAddView.as_view(), name='event_person_add'),
    path('events/<int:pk>/people/<int:person_pk>/', views.EventPersonView.as_view(), name='event_person_edit'),
    path(
        'events/<int:pk>/people/<int:person_pk>/delete/', views.EventPersonDeleteView.as_view(),
        name='event_person_delete',
    ),
    path('events/<int:pk>/tasks/<int:task_pk>/done/', views.EventTaskDoneView.as_view(), name='event_task_done'),
    path('events/<int:pk>/occurrence/', views.EventOccurrenceView.as_view(), name='event_occurrence'),
    path('events/<int:pk>/journal/add/', views.EventJournalView.as_view(), name='event_journal_add'),
    path('events/<int:pk>/resolve/', views.EventResolveView.as_view(), name='event_resolve'),
    path('events/<int:pk>/end/', views.EventEndNowView.as_view(), name='event_end_now'),
    path('events/<int:pk>/ics/', views.EventICSView.as_view(), name='event_ics'),

    path('event-types/', include(get_model_urls('netbox_calendar', 'eventtype', detail=False))),
    path('event-types/<int:pk>/', include(get_model_urls('netbox_calendar', 'eventtype'))),
    path('event-roles/', include(get_model_urls('netbox_calendar', 'eventrole', detail=False))),
    path('event-roles/<int:pk>/', include(get_model_urls('netbox_calendar', 'eventrole'))),
    path('compliance-rules/', include(get_model_urls('netbox_calendar', 'compliancerule', detail=False))),
    path('compliance-rules/<int:pk>/', include(get_model_urls('netbox_calendar', 'compliancerule'))),
]
