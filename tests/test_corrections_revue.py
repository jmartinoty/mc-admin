"""Non-régression des bugs trouvés par la revue complète du 30/12/2026."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from adapters.doorman import DockerDoorman
from adapters.maintenance_session import InMemoryMaintenanceSession
from adapters.pending_restore import InMemoryPendingRestore
from adapters.scheduled_maintenance import JsonScheduledMaintenance
from adapters.temp_bans import JsonTempBans
from api import totp
from domain.errors import InvalidDuration, MaintenanceUnavailable, UpdateUnavailable
from domain.model import BackupProfile, PendingRestore, RecurringRestart
from domain.services.maintenance import next_reopen
from maintenance_scheduler import MAINTENANCE_USER
from restart_scheduler import SCHEDULED_RESTART_USER
from scheduler import SYSTEM_USER

from tests.fakes import (
    FakeBackupProfiles,
    FakeContainer,
    FakeDockerApi,
    FakeDoorman,
    FakeNotifier,
    FakeProfileBackup,
    FakeRecurringRestart,
    MutableClock,
    RecordingAudit,
)
from tests.test_maintenance import OWNER, _service

UTC = timezone.utc
T0 = datetime(2026, 7, 20, 3, 0, tzinfo=UTC)  # lundi, 05:00 à Paris


class ParisTest(unittest.TestCase):
    """Fuseau figé : ces bugs dépendent de l'heure locale."""

    def setUp(self):
        previous = os.environ.get("TZ")

        def restore():
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = "Europe/Paris"
        time.tzset()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)


class _DockerContainer:
    name, status = "mc-doorman", "created"

    def start(self):
        self.status = "running"

    def stop(self, timeout=None):
        self.status = "exited"


class _DockerClient:
    def __init__(self):
        self.container, self.down, self.containers = _DockerContainer(), False, self
        self.api = FakeDockerApi({"mc-doorman": self.container})  # actions par nom

    def get(self, _name):
        if self.down:
            raise ConnectionError("proxy injoignable")
        return self.container


class TestReouvertureAutomatique(ParisTest):
    def _closed(self):
        self.client, self.clock = _DockerClient(), MutableClock(T0)
        self.container, self.session = FakeContainer(), InMemoryMaintenanceSession()
        svc = _service(
            doorman=DockerDoorman("mc-doorman", str(self.dir / "c.json"), client=self.client),
            container=self.container, clock=self.clock, session=self.session)
        svc.enter_maintenance(OWNER, reopen_hhmm="06:00")
        return svc

    def test_un_proxy_muet_ne_fait_pas_oublier_l_heure(self):
        svc = self._closed()
        self.client.down = True
        svc.tick_maintenance(MAINTENANCE_USER)
        self.client.down = False
        self.assertIsNotNone(self.session.get())
        self.clock.moment = T0 + timedelta(hours=2)
        svc.tick_maintenance(MAINTENANCE_USER)
        self.assertEqual(self.container.starts, 1)
        self.assertEqual(self.client.container.status, "exited")

    def test_portier_disparu_serveur_arrete_rouvre_quand_meme_a_l_heure(self):
        svc = self._closed()
        self.client.container.status = "exited"  # NAS redémarré
        svc.tick_maintenance(MAINTENANCE_USER)
        self.assertEqual(self.container.starts, 0)
        self.clock.moment = T0 + timedelta(hours=2)
        svc.tick_maintenance(MAINTENANCE_USER)
        self.assertEqual(self.container.starts, 1)

    def test_portier_illisible_leve_au_lieu_de_repondre_non(self):
        self._closed()
        self.client.down = True
        with self.assertRaises(MaintenanceUnavailable):
            DockerDoorman("mc-doorman", "x", client=self.client).is_running()

    def test_changement_d_heure(self):
        for closed in (datetime(2027, 3, 27, 22, tzinfo=UTC), datetime(2026, 10, 24, 21, tzinfo=UTC)):
            reopen = next_reopen(closed, "06:00")
            self.assertEqual(f"{reopen.astimezone():%H:%M}", "06:00")


class TestEcheances(ParisTest):
    def _run(self, svc, clock, minutes, tick, user):
        for _ in range(minutes * 6):
            clock.moment += timedelta(seconds=10)
            tick(user)

    def test_maintenance_a_minuit_part_une_seule_fois(self):
        clock, container = MutableClock(datetime(2026, 7, 20, 21, 50, tzinfo=UTC)), FakeContainer()
        svc = _service(clock=clock, container=container,
                       scheduled_maintenance=JsonScheduledMaintenance(str(self.dir / "s.json")))
        svc.add_scheduled_maintenance(OWNER, kind="weekly", time_hhmm="00:00", weekdays=(1,))
        self._run(svc, clock, 9, svc.tick_maintenance, MAINTENANCE_USER)
        self.assertEqual(container.stops, 0)
        self._run(svc, clock, 2, svc.tick_maintenance, MAINTENANCE_USER)
        self.assertEqual(container.stops, 1)
        svc.exit_maintenance(OWNER)
        self._run(svc, clock, 10, svc.tick_maintenance, MAINTENANCE_USER)
        self.assertEqual(container.stops, 1)

    def test_maintenance_de_minuit_annulee_la_veille_ne_revient_pas(self):
        clock, container = MutableClock(datetime(2026, 7, 20, 21, 50, tzinfo=UTC)), FakeContainer()
        svc = _service(clock=clock, container=container,
                       scheduled_maintenance=JsonScheduledMaintenance(str(self.dir / "s.json")))
        svc.add_scheduled_maintenance(OWNER, kind="weekly", time_hhmm="00:00", weekdays=tuple(range(7)))
        self._run(svc, clock, 7, svc.tick_maintenance, MAINTENANCE_USER)
        svc.cancel_pending_maintenance(OWNER)
        self._run(svc, clock, 10, svc.tick_maintenance, MAINTENANCE_USER)
        self.assertEqual(container.stops, 0)

    def test_redemarrage_quotidien_a_minuit(self):
        clock, container = MutableClock(datetime(2026, 7, 20, 21, 50, tzinfo=UTC)), FakeContainer()
        svc = _service(clock=clock, container=container)
        svc._recurring_restart = FakeRecurringRestart()
        svc._recurring_restart.set_config(RecurringRestart(time_hhmm="00:00", lead_seconds=300))
        self._run(svc, clock, 20, svc.tick_scheduled_restart, SCHEDULED_RESTART_USER)
        self.assertEqual(container.restarts, 1)

    def test_heure_deja_passee_aujourd_hui_refusee(self):
        store = JsonScheduledMaintenance(str(self.dir / "s.json"))
        svc = _service(clock=MutableClock(T0), scheduled_maintenance=store)
        with self.assertRaises(InvalidDuration):
            svc.add_scheduled_maintenance(OWNER, kind="once", date="2026-07-20", time_hhmm="04:00")
        self.assertEqual(store.list(), [])


class TestFermetureImmediate(ParisTest):
    def test_remplace_l_annonce_sans_fausse_alerte(self):
        clock, notifier, container = MutableClock(T0), FakeNotifier(), FakeContainer()
        svc = _service(clock=clock, notifier=notifier, container=container)
        svc.enter_maintenance(OWNER, grace_minutes=10)
        svc.enter_maintenance(OWNER)
        clock.moment += timedelta(minutes=11)
        svc.tick_maintenance(MAINTENANCE_USER)
        self.assertEqual(container.stops, 1)
        self.assertEqual([n for n in notifier.sent if n[2] == "error"], [])

    def test_annonce_echue_serveur_deja_ferme(self):
        clock, container, doorman = MutableClock(T0), FakeContainer(), FakeDoorman()
        svc = _service(clock=clock, container=container, doorman=doorman)
        svc.enter_maintenance(OWNER, grace_minutes=10)
        doorman.running = True
        clock.moment += timedelta(minutes=11)
        svc.tick_maintenance(MAINTENANCE_USER)
        self.assertEqual(container.stops, 0)
        self.assertIsNone(svc._pending_maintenance.status())


class TestAutres(ParisTest):
    def test_ban_definitif_annule_la_levee_quelle_que_soit_la_casse(self):
        svc = _service()
        svc._temp_bans = JsonTempBans(str(self.dir / "b.json"))
        svc.ban_temporary(OWNER, "Steve", 1)
        svc.ban(OWNER, "steve")
        self.assertEqual(svc._temp_bans.pending(), [])

    def test_mise_a_jour_refusee_pendant_une_restauration(self):
        pending, audit = InMemoryPendingRestore(), RecordingAudit()
        pending.set(PendingRestore(filename="a.tar.gz", requested_by="j",
                                   deadline=T0 + timedelta(minutes=9)))
        svc = _service(pending_restore=pending, audit=audit)
        with self.assertRaises(UpdateUnavailable):
            svc.apply_update(OWNER, force=True)
        self.assertEqual(svc._updater.applied, 0)
        self.assertEqual(audit.entries[-1].outcome, "denied")

    def test_deux_profils_a_la_meme_heure_tournent_l_un_apres_l_autre(self):
        class Backup(FakeProfileBackup):
            def trigger_profile(self, **kwargs):
                assert not self.running
                self.running = True
                return super().trigger_profile(**kwargs)

        clock, backup = MutableClock(T0), Backup()
        svc = _service(clock=clock)
        svc._profile_backup = backup
        svc._backup_profiles = FakeBackupProfiles([
            BackupProfile(id=i, name=i, include=("all",), dest=f"profiles/{i}", hours=0.0, daily_at="04:00")
            for i in ("un", "deux")])
        svc.tick_backup_profiles(SYSTEM_USER)
        self.assertIsNone(svc._backup_profiles.get("deux").last_run)
        backup.running = False
        svc.tick_backup_profiles(SYSTEM_USER)
        self.assertEqual([c["name"] for c in backup.calls], ["mc-un", "mc-deux"])

    def test_code_2fa_en_chiffres_unicode_refuse(self):
        self.assertFalse(totp.verify(totp.generate_secret(), "²²²²²²"))
