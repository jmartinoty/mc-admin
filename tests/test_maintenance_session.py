"""Stockage de la maintenance en cours (adapters/maintenance_session)."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone

from adapters.atomic_json import CorruptJsonError
from adapters.maintenance_session import JsonMaintenanceSession
from domain.model import MaintenanceSession

T0 = datetime(2026, 11, 3, 9, 15, tzinfo=timezone.utc)


class TestJsonMaintenanceSession(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(self.path)
        self.addCleanup(lambda: os.path.exists(self.path) and os.remove(self.path))
        self.store = JsonMaintenanceSession(self.path)

    def test_vide_au_depart(self):
        self.assertIsNone(self.store.get())

    def test_aller_retour_survit_a_un_nouveau_lecteur(self):
        # « Survit à un redémarrage de mc-admin » : une autre instance relit.
        session = MaintenanceSession(engaged_at=T0, requested_by="jeremy",
                                     message="Migration", reopen_at=T0.replace(hour=13))
        self.store.set(session)
        self.assertEqual(JsonMaintenanceSession(self.path).get(), session)

    def test_reouverture_manuelle_conservee(self):
        self.store.set(MaintenanceSession(engaged_at=T0, requested_by="jeremy"))
        self.assertIsNone(self.store.get().reopen_at)

    def test_effacer(self):
        self.store.set(MaintenanceSession(engaged_at=T0, requested_by="jeremy"))
        self.store.clear()
        self.store.clear()                         # idempotent
        self.assertIsNone(self.store.get())

    def test_fichier_illisible_vaut_aucune_session_mais_n_est_pas_ecrase(self):
        with open(self.path, "w") as fh:
            fh.write("{pas du json")
        self.assertIsNone(self.store.get())        # l'accueil ne casse pas
        with self.assertRaises(CorruptJsonError):  # une mutation n'écrase rien en silence
            self.store.set(MaintenanceSession(engaged_at=T0, requested_by="jeremy"))


if __name__ == "__main__":
    unittest.main()
