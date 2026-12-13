import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.database import Base, get_db
from app.models.audit_log import AuditLog
from app.models.issue import Issue
from app.models.user import User
from app.routes.auth import router as auth_router
from app.services.auth_service import get_optional_current_user
from app.routes.issues import router as issues_router
from app.services.auth_service import get_current_user
from migrations.add_phase_2i_issue_fields import NEW_COLUMNS, migrate
from migrations.add_phase_2j_interaction_support import (
    NEW_COLUMNS as PHASE_2J_COLUMNS,
    migrate as migrate_phase_2j,
)


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.app = FastAPI()
        self.app.include_router(auth_router, prefix="/api")

        def override_db():
            with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = override_db
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.dependency_overrides.clear()
        self.engine.dispose()

    def test_registration_login_and_database_backed_identity(self):
        registered = self.client.post(
            "/api/auth/register",
            json={
                "full_name": "Test Citizen",
                "email": "citizen@example.com",
                "password": "secure-test-password",
            },
        )
        self.assertEqual(registered.status_code, 201)
        self.assertEqual(registered.json()["role"], "citizen")
        self.assertNotIn("password_hash", registered.json())

        role_spoof = self.client.post(
            "/api/auth/register",
            json={
                "full_name": "Escalation Attempt",
                "email": "spoof@example.com",
                "password": "secure-test-password",
                "role": "admin",
            },
        )
        self.assertEqual(role_spoof.status_code, 422)

        with patch.dict(
            os.environ,
            {"URBANFIX_SECRET_KEY": "test-only-signing-key-longer-than-32-bytes"},
        ):
            login = self.client.post(
                "/api/auth/login",
                json={
                    "email": "citizen@example.com",
                    "password": "secure-test-password",
                },
            )
            self.assertEqual(login.status_code, 200)
            token = login.json()["access_token"]
            identity = self.client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(identity.status_code, 200)
            self.assertEqual(identity.json()["role"], "citizen")
            self.assertNotIn("password_hash", identity.json())

        denied = self.client.post(
            "/api/auth/login",
            json={"email": "citizen@example.com", "password": "wrong-password"},
        )
        self.assertEqual(denied.status_code, 401)


class IssueVerificationAssignmentTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        with self.Session() as db:
            self.citizen = User(
                full_name="Citizen",
                email="citizen@example.test",
                password_hash="test-hash",
                role="citizen",
            )
            self.officer = User(
                full_name="Officer",
                email="officer@example.test",
                password_hash="test-hash",
                role="officer",
            )
            self.other_officer = User(
                full_name="Other Officer",
                email="other@example.test",
                password_hash="test-hash",
                role="officer",
            )
            self.admin = User(
                full_name="Admin",
                email="admin@example.test",
                password_hash="test-hash",
                role="admin",
            )
            db.add_all([self.citizen, self.officer, self.other_officer, self.admin])
            db.commit()
            self.actor = self.officer
            self.issue = Issue(
                ticket_id="UF-TEST-0001",
                category="pothole",
                severity="Urgent",
                description="Test issue",
                landmark="Main road",
                latitude=13.0,
                longitude=75.0,
                status="reported",
                is_anonymous=False,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            db.add(self.issue)
            db.commit()
            self.issue_id = self.issue.id

        self.app = FastAPI()
        self.app.include_router(issues_router, prefix="/api")

        def override_db():
            with self.Session() as db:
                yield db

        def override_user():
            return self.actor

        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[get_current_user] = override_user
        self.app.dependency_overrides[get_optional_current_user] = override_user
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.dependency_overrides.clear()
        self.engine.dispose()

    def _set_status(self, status_value):
        with self.Session() as db:
            db.query(Issue).filter(Issue.id == self.issue_id).update(
                {"status": status_value}
            )
            db.commit()

    def _issue(self):
        with self.Session() as db:
            return db.get(Issue, self.issue_id)

    def _audits(self, action=None):
        with self.Session() as db:
            query = db.query(AuditLog).filter(AuditLog.issue_id == self.issue_id)
            if action is not None:
                query = query.filter(AuditLog.action == action)
            return query.order_by(AuditLog.id).all()

    def test_verification_records_authenticated_actor_notes_and_audit(self):
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/verify",
            json={"verification_notes": "  Confirmed on site.  "},
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["verified_by_id"], self.officer.id)
        self.assertEqual(result["verification_notes"], "Confirmed on site.")
        self.assertIsNotNone(result["verified_at"])
        audit = self._audits("issue_verified")[0]
        self.assertEqual(audit.user_id, self.officer.id)
        self.assertEqual(json.loads(audit.details)["verification_notes"], "Confirmed on site.")

    def test_verification_rejects_wrong_status_and_citizen_actor(self):
        self._set_status("verified")
        response = self.client.patch("/api/issues/UF-TEST-0001/verify", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._audits(), [])

        self.actor = self.citizen
        self._set_status("reported")
        response = self.client.patch("/api/issues/UF-TEST-0001/verify", json={})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._issue().status, "reported")

    def test_admin_can_verify_and_assign(self):
        self.actor = self.admin
        verification = self.client.patch(
            "/api/issues/UF-TEST-0001/verify",
            json={"verification_notes": "Admin inspection"},
        )
        self.assertEqual(verification.status_code, 200)

        assignment = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_crew": "Municipal Crew"},
        )
        self.assertEqual(assignment.status_code, 200)
        self.assertEqual(assignment.json()["assigned_by_id"], self.admin.id)
        self.assertEqual(
            [audit.user_id for audit in self._audits()],
            [self.admin.id, self.admin.id],
        )

    def test_assignment_requires_target_and_valid_officer(self):
        self._set_status("verified")
        missing_target = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assignment_notes": "dispatch"},
        )
        self.assertEqual(missing_target.status_code, 422)

        missing_user = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_to_user_id": 99999},
        )
        self.assertEqual(missing_user.status_code, 404)

        citizen_target = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_to_user_id": self.citizen.id},
        )
        self.assertEqual(citizen_target.status_code, 400)
        self.assertEqual(self._issue().status, "verified")
        self.assertEqual(self._audits(), [])

    def test_assignment_records_fields_and_cannot_spoof_actor(self):
        self._set_status("verified")
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={
                "assigned_to_user_id": self.other_officer.id,
                "assigned_crew": "  Road Crew 4 ",
                "assignment_notes": "  Dispatch today ",
            },
        )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["status"], "assigned")
        self.assertEqual(result["assigned_to_user_id"], self.other_officer.id)
        self.assertEqual(result["assigned_crew"], "Road Crew 4")
        self.assertEqual(result["assignment_notes"], "Dispatch today")
        self.assertEqual(result["assigned_by_id"], self.officer.id)
        self.assertIsNotNone(result["assigned_at"])
        audit = self._audits("issue_assigned")[0]
        self.assertEqual(audit.user_id, self.officer.id)
        self.assertEqual(json.loads(audit.details)["assignment"]["assigned_crew"], "Road Crew 4")

        spoofed_actor = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_crew": "Other crew", "assigned_by_id": self.admin.id},
        )
        self.assertEqual(spoofed_actor.status_code, 422)

    def test_assignment_rejects_wrong_status_and_citizen_actor(self):
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_crew": "Road Crew"},
        )
        self.assertEqual(response.status_code, 400)

        self.actor = self.citizen
        self._set_status("verified")
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/assign",
            json={"assigned_crew": "Road Crew"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._issue().status, "verified")

    def test_reassignment_is_admin_only_and_logs_old_and_new_targets(self):
        self._set_status("assigned")
        with self.Session() as db:
            issue = db.get(Issue, self.issue_id)
            issue.assigned_to_user_id = self.officer.id
            issue.assigned_crew = "Old crew"
            issue.assigned_by_id = self.officer.id
            issue.assigned_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
            issue.assignment_notes = "Old instructions"
            db.commit()

        denied = self.client.patch(
            "/api/issues/UF-TEST-0001/reassign",
            json={"assigned_crew": "New crew"},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self._audits(), [])

        self.actor = self.admin
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/reassign",
            json={
                "assigned_to_user_id": self.other_officer.id,
                "assigned_crew": "New crew",
                "assignment_notes": "New instructions",
            },
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["status"], "assigned")
        self.assertEqual(result["assigned_by_id"], self.admin.id)
        self.assertEqual(result["assigned_to_user_id"], self.other_officer.id)
        self.assertEqual(result["assigned_crew"], "New crew")
        self.assertIsNotNone(result["reassigned_at"])
        audit = self._audits("issue_reassigned")[0]
        details = json.loads(audit.details)
        self.assertEqual(audit.user_id, self.admin.id)
        self.assertEqual(details["previous_assignment"]["assigned_crew"], "Old crew")
        self.assertEqual(
            details["previous_assignment"]["assigned_to_user_id"], self.officer.id
        )
        self.assertEqual(details["new_assignment"]["assigned_crew"], "New crew")

    def test_reassignment_requires_assigned_status_and_valid_target(self):
        self.actor = self.admin
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/reassign",
            json={"assigned_crew": "New crew"},
        )
        self.assertEqual(response.status_code, 400)

        self._set_status("assigned")
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/reassign",
            json={"assigned_to_user_id": self.citizen.id},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._issue().assigned_by_id, None)

    def test_audit_failure_rolls_back_verification(self):
        with patch(
            "app.services.issue_service.create_issue_audit_log",
            side_effect=SQLAlchemyError("audit write failed"),
        ):
            response = self.client.patch(
                "/api/issues/UF-TEST-0001/verify",
                json={"verification_notes": "Must rollback"},
            )

        self.assertEqual(response.status_code, 500)
        issue = self._issue()
        self.assertEqual(issue.status, "reported")
        self.assertIsNone(issue.verified_by_id)
        self.assertEqual(self._audits(), [])

    def test_audit_failure_rolls_back_assignment(self):
        self._set_status("verified")
        with patch(
            "app.services.issue_service.create_issue_audit_log",
            side_effect=SQLAlchemyError("audit write failed"),
        ):
            response = self.client.patch(
                "/api/issues/UF-TEST-0001/assign",
                json={"assigned_crew": "Must rollback"},
            )

        self.assertEqual(response.status_code, 500)
        issue = self._issue()
        self.assertEqual(issue.status, "verified")
        self.assertIsNone(issue.assigned_crew)
        self.assertIsNone(issue.assigned_by_id)
        self.assertEqual(self._audits(), [])

    def test_existing_status_workflow_still_supports_non_phase_2i_transitions(self):
        self._set_status("assigned")
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/status",
            json={"status": "in-progress"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "in-progress")
        self.assertEqual(self._audits("status_changed")[0].user_id, self.officer.id)

    def test_existing_issue_reporting_and_read_endpoints_still_work(self):
        self.actor = self.citizen
        created = self.client.post(
            "/api/issues",
            json={
                "category": "pothole",
                "severity": "Urgent",
                "description": "A new report",
                "landmark": "Bus stand",
                "latitude": 13.1,
                "longitude": 75.1,
            },
        )
        self.assertEqual(created.status_code, 201)
        ticket_id = created.json()["ticket_id"]
        self.assertEqual(created.json()["status"], "reported")
        self.assertIsNone(created.json()["verified_by_id"])

        retrieved = self.client.get(f"/api/issues/{ticket_id}")
        listed = self.client.get("/api/issues")
        self.assertEqual(retrieved.status_code, 200)
        self.assertEqual(retrieved.json()["ticket_id"], ticket_id)
        self.assertIn(ticket_id, {issue["ticket_id"] for issue in listed.json()})

    def test_public_feed_and_activity_omit_private_actor_and_notes(self):
        with self.Session() as db:
            issue = db.get(Issue, self.issue_id)
            issue.reporter_id = self.citizen.id
            db.add(
                AuditLog(
                    issue_id=self.issue_id,
                    user_id=self.officer.id,
                    action="issue_verified",
                    details='{"verification_notes":"internal note must stay private"}',
                )
            )
            db.commit()

        feed = self.client.get("/api/issues/public")
        self.assertEqual(feed.status_code, 200)
        public_issue = feed.json()["items"][0]
        self.assertNotIn("reporter_id", public_issue)
        self.assertNotIn("verified_by_id", public_issue)
        self.assertNotIn("assignment_notes", public_issue)

        detail = self.client.get("/api/issues/public/UF-TEST-0001")
        self.assertEqual(detail.status_code, 200)
        activity = detail.json()["activity"]
        self.assertTrue(any(event["action"] == "Verified" for event in activity))
        self.assertNotIn(
            "internal note must stay private",
            json.dumps(activity),
        )

    def test_guest_reporting_is_anonymous_and_publicly_trackable(self):
        self.app.dependency_overrides[get_optional_current_user] = lambda: None
        response = self.client.post(
            "/api/issues",
            json={
                "category": "water",
                "severity": "Urgent",
                "landmark": "West market",
                "latitude": 13.2,
                "longitude": 75.8,
                "is_anonymous": False,
            },
        )
        self.assertEqual(response.status_code, 201)
        created = response.json()
        self.assertTrue(created["is_anonymous"])
        self.assertIsNone(created["reporter_id"])

        public = self.client.get(f"/api/issues/public/{created['ticket_id']}")
        self.assertEqual(public.status_code, 200)
        self.assertNotIn("reporter_id", public.json())
        self.assertEqual(public.json()["activity"][0]["action"], "Reported")

    def test_public_search_pagination_and_nearby_filters(self):
        with self.Session() as db:
            db.add(
                Issue(
                    ticket_id="UF-TEST-0002",
                    category="water",
                    severity="Moderate",
                    description="Leaking pipe",
                    landmark="North avenue",
                    latitude=13.2,
                    longitude=75.2,
                    status="reported",
                    is_anonymous=True,
                    created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
            db.commit()

        searched = self.client.get("/api/issues/public?search=Main%20road")
        self.assertEqual(searched.status_code, 200)
        self.assertEqual(searched.json()["total"], 1)

        page = self.client.get("/api/issues/public?limit=1&offset=1")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.json()["total"], 2)
        self.assertEqual(len(page.json()["items"]), 1)

        nearby = self.client.get(
            "/api/issues/public/nearby?latitude=13&longitude=75&radius_meters=500"
        )
        self.assertEqual(nearby.status_code, 200)
        self.assertEqual([issue["ticket_id"] for issue in nearby.json()], ["UF-TEST-0001"])

    def test_resolution_requires_after_photo_and_citizen_actions_use_dedicated_routes(self):
        self._set_status("in-progress")
        response = self.client.patch(
            "/api/issues/UF-TEST-0001/status",
            json={"status": "resolved"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._issue().status, "in-progress")

        self.actor = self.citizen
        forbidden = self.client.patch(
            "/api/issues/UF-TEST-0001/status",
            json={"status": "confirmed"},
        )
        self.assertEqual(forbidden.status_code, 403)

        self._set_status("resolved")
        confirmed = self.client.patch("/api/issues/UF-TEST-0001/confirm")
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["status"], "confirmed")

    def test_citizen_vote_is_persistent_idempotent_and_removable(self):
        self.actor = self.citizen
        first = self.client.put("/api/issues/UF-TEST-0001/vote")
        repeated = self.client.put("/api/issues/UF-TEST-0001/vote")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["upvotes"], 1)
        self.assertEqual(repeated.json()["upvotes"], 1)
        self.assertTrue(repeated.json()["upvoted"])

        removed = self.client.delete("/api/issues/UF-TEST-0001/vote")
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json()["upvotes"], 0)
        self.assertFalse(removed.json()["upvoted"])

    def test_photo_upload_validates_image_and_appears_in_public_record(self):
        from io import BytesIO

        image_buffer = BytesIO()
        Image.new("RGB", (4, 4), color="blue").save(image_buffer, format="PNG")
        image_buffer.seek(0)
        self.actor = self.citizen
        with self.Session() as db:
            db.get(Issue, self.issue_id).reporter_id = self.citizen.id
            db.commit()
        with tempfile.TemporaryDirectory() as upload_dir:
            with patch("app.services.photo_service.UPLOADS_DIR", Path(upload_dir)):
                response = self.client.post(
                    "/api/issues/UF-TEST-0001/photos",
                    data={"photo_type": "before"},
                    files={"file": ("../unsafe.png", image_buffer, "image/png")},
                )
                self.assertEqual(response.status_code, 201)
                self.assertTrue(Path(upload_dir, response.json()["filename"]).is_file())
                public = self.client.get("/api/issues/public/UF-TEST-0001")
                self.assertEqual(public.status_code, 200)
                self.assertTrue(public.json()["photos"][0]["url"].startswith("/uploads/"))

                invalid = self.client.post(
                    "/api/issues/UF-TEST-0001/photos",
                    data={"photo_type": "before"},
                    files={"file": ("not-image.png", b"not an image", "image/png")},
                )
                self.assertEqual(invalid.status_code, 400)

                self._set_status("in-progress")
                self.actor = self.officer
                after_image = BytesIO()
                Image.new("RGB", (4, 4), color="green").save(after_image, format="PNG")
                after_image.seek(0)
                uploaded_after = self.client.post(
                    "/api/issues/UF-TEST-0001/photos",
                    data={"photo_type": "after"},
                    files={"file": ("repair.png", after_image, "image/png")},
                )
                self.assertEqual(uploaded_after.status_code, 201)
                resolved = self.client.patch(
                    "/api/issues/UF-TEST-0001/status",
                    json={"status": "resolved", "notes": "Repair complete"},
                )
                self.assertEqual(resolved.status_code, 200)
                self.assertIsNotNone(resolved.json()["resolved_at"])

    def test_analytics_and_export_endpoints_use_database_data(self):
        analytics = self.client.get("/api/issues/analytics")
        self.assertEqual(analytics.status_code, 200)
        self.assertEqual(analytics.json()["total_issues"], 1)
        self.assertIn("pothole", analytics.json()["by_category"])

        csv_export = self.client.get("/api/issues/export.csv")
        self.assertEqual(csv_export.status_code, 200)
        self.assertIn("ticket_id,category", csv_export.text)
        geojson = self.client.get("/api/issues/export.geojson")
        self.assertEqual(geojson.status_code, 200)
        self.assertEqual(geojson.json()["type"], "FeatureCollection")
        self.assertEqual(len(geojson.json()["features"]), 1)


class Phase2IMigrationTests(unittest.TestCase):
    def test_migration_adds_only_missing_columns_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "urbanfix.db"
            backup_path = Path(temp_dir) / "urbanfix-backup.db"
            with sqlite3.connect(database_path) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
                db.execute(
                    """
                    CREATE TABLE issues (
                        id INTEGER PRIMARY KEY,
                        ticket_id TEXT NOT NULL UNIQUE,
                        category TEXT NOT NULL,
                        severity TEXT NOT NULL,
                        description TEXT,
                        landmark TEXT NOT NULL,
                        latitude FLOAT NOT NULL,
                        longitude FLOAT NOT NULL,
                        status TEXT NOT NULL,
                        is_anonymous BOOLEAN NOT NULL,
                        reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
                db.execute(
                    "INSERT INTO issues VALUES (1, ?, 'pothole', 'Urgent', 'Preserve me', "
                    "'Bus stand', 13.3161, 75.772, 'reported', 0, NULL, 'created', 'updated')",
                    ("UF-20261213-JNJS",),
                )
            db.close()

            backup, added = migrate(database_path, backup_path)
            self.assertEqual(backup, backup_path)
            self.assertTrue(backup_path.exists())
            self.assertEqual(added, tuple(NEW_COLUMNS))

            repeated_backup_path = Path(temp_dir) / "urbanfix-backup-repeat.db"
            _, repeated_added = migrate(database_path, repeated_backup_path)
            self.assertEqual(repeated_added, ())

            with sqlite3.connect(database_path) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    db.execute(
                        "SELECT description, status FROM issues WHERE ticket_id=?",
                        ("UF-20261213-JNJS",),
                    ).fetchone(),
                    ("Preserve me", "reported"),
                )
                columns = {
                    row[1] for row in db.execute("PRAGMA table_info(issues)")
                }
                self.assertTrue(set(NEW_COLUMNS).issubset(columns))
            db.close()


class Phase2JMigrationTests(unittest.TestCase):
    def test_additive_migration_preserves_existing_rows_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "urbanfix.db"
            first_backup = Path(temp_dir) / "backup-1.db"
            repeated_backup = Path(temp_dir) / "backup-2.db"
            with sqlite3.connect(database_path) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(
                    """
                    CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL);
                    CREATE TABLE issues (
                        id INTEGER PRIMARY KEY,
                        ticket_id TEXT NOT NULL UNIQUE,
                        reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        status TEXT NOT NULL,
                        description TEXT
                    );
                    CREATE TABLE photos (
                        id INTEGER PRIMARY KEY,
                        issue_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE
                    );
                    CREATE TABLE audit_logs (
                        id INTEGER PRIMARY KEY,
                        issue_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE
                    );
                    INSERT INTO users VALUES (1, 'preserve@example.test');
                    INSERT INTO issues VALUES (1, 'UF-20261213-JNJS', 1, 'reported', 'Preserve exactly');
                    INSERT INTO photos VALUES (1, 1);
                    INSERT INTO audit_logs VALUES (1, 1);
                    """
                )
            db.close()

            backup, added, vote_table_added = migrate_phase_2j(database_path, first_backup)
            self.assertEqual(backup, first_backup)
            self.assertTrue(first_backup.is_file())
            self.assertEqual(added, tuple(PHASE_2J_COLUMNS))
            self.assertTrue(vote_table_added)

            _, repeated_added, repeated_vote_table_added = migrate_phase_2j(
                database_path,
                repeated_backup,
            )
            self.assertEqual(repeated_added, ())
            self.assertFalse(repeated_vote_table_added)

            with sqlite3.connect(database_path) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(
                    db.execute(
                        """
                        SELECT i.ticket_id, i.status, i.description, u.email,
                               (SELECT COUNT(*) FROM photos WHERE issue_id=i.id),
                               (SELECT COUNT(*) FROM audit_logs WHERE issue_id=i.id)
                        FROM issues i JOIN users u ON u.id=i.reporter_id
                        WHERE i.ticket_id=?
                        """,
                        ("UF-20261213-JNJS",),
                    ).fetchone(),
                    ("UF-20261213-JNJS", "reported", "Preserve exactly", "preserve@example.test", 1, 1),
                )
                columns = {row[1] for row in db.execute("PRAGMA table_info(issues)")}
                self.assertTrue(set(PHASE_2J_COLUMNS).issubset(columns))
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM sqlite_master "
                        "WHERE type='table' AND name='issue_votes'"
                    ).fetchone()[0],
                    1,
                )
            db.close()


if __name__ == "__main__":
    unittest.main()
