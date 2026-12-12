"""Celery app for x-monitor v2.

Usage::

    celery -A project worker -l INFO
    celery -A project beat -l INFO
"""
from __future__ import annotations

import os

from celery import Celery
from celery.signals import task_postrun, task_prerun

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "project.settings")

app = Celery("xmonitor")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@task_prerun.connect(weak=False)
def _close_old_db_connections_prerun(**kwargs):
    from django.db import close_old_connections

    close_old_connections()


@task_postrun.connect(weak=False)
def _close_old_db_connections_postrun(**kwargs):
    from django.db import close_old_connections

    close_old_connections()
