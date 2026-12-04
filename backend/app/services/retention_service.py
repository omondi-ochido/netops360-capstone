"""Data retention and archival service for monitoring logs, incidents, and backups."""
import logging
from datetime import timedelta

from app.utils.timeutil import utcnow

logger = logging.getLogger(__name__)


class RetentionService:
    """Applies configured retention policies safely across operational tables."""

    def __init__(self, repo, config):
        self.repo = repo
        self.config = config

    def run_cleanup(self) -> dict:
        now = utcnow()
        mon_cutoff = (now - timedelta(days=int(self.config.monitoring_retention_days))).isoformat()
        inc_cutoff = (now - timedelta(days=int(self.config.incident_archive_days))).isoformat()
        backup_cutoff = (now - timedelta(days=int(self.config.backup_retention_days))).isoformat()
        keep_count = int(self.config.backup_retention_count)

        pruned_monitoring = 0
        archived_incidents = 0
        pruned_backups = 0

        if hasattr(self.repo, "prune_monitoring_logs"):
            pruned_monitoring = self.repo.prune_monitoring_logs(mon_cutoff)
        if hasattr(self.repo, "archive_resolved_incidents"):
            archived_incidents = self.repo.archive_resolved_incidents(inc_cutoff)
        if hasattr(self.repo, "prune_old_backups"):
            pruned_backups = self.repo.prune_old_backups(
                keep_latest=keep_count, older_than=backup_cutoff,
            )

        summary = {
            "monitoring_logs_pruned": pruned_monitoring,
            "incidents_archived": archived_incidents,
            "backups_pruned": pruned_backups,
            "run_at": now.isoformat(),
        }
        logger.info("Retention cleanup completed: %s", summary)
        return summary
