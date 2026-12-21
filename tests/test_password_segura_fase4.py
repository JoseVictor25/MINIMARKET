"""
Punto 20: contraseñas con sal (PBKDF2-SHA256) y cambio obligatorio inicial.

Cubre:
  - Constante de 600.000 iteraciones en config.
  - set_password genera PBKDF2 con sal aleatoria y verificar_password usa
    comparación segura.
  - Los hashes SHA-256 legacy siguen funcionando y se migran de forma perezosa
    en el primer login correcto (idempotente, sin tocar los PBKDF2).
  - La migración de esquema agrega debe_cambiar_password, hace respaldo previo,
    marca solo a los usuarios con hash de admin123 y es idempotente.
  - La semilla crea admin/admin123 con hash PBKDF2 y cambio obligatorio.
  - Reglas de contraseña nueva: mínimo 8, confirmación, distinta de la actual
    y distinta de admin123.
  - Login y auto-login no dejan continuar sin cambiar la contraseña inicial.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import config
from database import Base, _migrar_esquema, _seed
from models.usuario import (
    Usuario,
    es_hash_legacy,
    hash_password,
    verificar_password_hash,
)
from services.usuario_service import (
    autenticar_usuario,
    cambiar_password_usuario,
    validar_password_nueva,
)

_app = QApplication.instance() or QApplication([])

_LEGACY_ADMIN = hashlib.sha256(b"admin123").hexdigest()
_LEGACY_OTRA = hashlib.sha256(b"OtraClave123").hexdigest()
_PBKDF2_600K = re.compile(
    r"^pbkdf2_sha256\$600000\$([0-9a-f]{32})\$([0-9a-f]{64})$"
)


class PasswordHashTest(unittest.TestCase):

    def test_constante_iteraciones_es_600000(self):
        self.assertEqual(config.PBKDF2_ITERACIONES, 600_000)

    def test_set_password_usa_pbkdf2_sal_aleatoria_y_formato_esperado(self):
        u1 = Usuario(username="u1", nombre_completo="Uno", rol="cajero", activo=True)
        u2 = Usuario(username="u2", nombre_completo="Dos", rol="cajero", activo=True)
        u1.set_password("ClaveSegura1")
        u2.set_password("ClaveSegura1")

        m1 = _PBKDF2_600K.fullmatch(u1.password_hash)
        m2 = _PBKDF2_600K.fullmatch(u2.password_hash)
        self.assertIsNotNone(m1, u1.password_hash)
        self.assertIsNotNone(m2, u2.password_hash)
        # Misma contraseña, sal distinta => hash distinto.
        self.assertNotEqual(m1.group(1), m2.group(1))
        self.assertNotEqual(u1.password_hash, u2.password_hash)
        self.assertLessEqual(len(u1.password_hash), 255)

        self.assertTrue(u1.verificar_password("ClaveSegura1"))
        self.assertFalse(u1.verificar_password("ClaveSegura2"))
        self.assertFalse(u1.requiere_migracion_password())

    def test_hash_legacy_sha256_se_verifica_y_se_detecta(self):
        u = Usuario(
            username="viejo",
            password_hash=hashlib.sha256(b"ClaveVieja1").hexdigest(),
            nombre_completo="Viejo",
            rol="cajero",
            activo=True,
        )
        self.assertTrue(u.verificar_password("ClaveVieja1"))
        self.assertFalse(u.verificar_password("Otra"))
        self.assertTrue(u.requiere_migracion_password())
        self.assertTrue(es_hash_legacy(u.password_hash))
        self.assertFalse(es_hash_legacy("hash-invalido"))
        self.assertFalse(verificar_password_hash("x", "hash-invalido"))
        self.assertFalse(verificar_password_hash("x", None))
        self.assertFalse(
            verificar_password_hash("x", "pbkdf2_sha256$0$00$00")
        )
        self.assertFalse(
            verificar_password_hash("x", "pbkdf2_sha256$1000$zz$zz")
        )

    def test_verificacion_lee_iteraciones_del_hash_guardado(self):
        h = hash_password("ClaveRapida1", iteraciones=1000)
        self.assertTrue(h.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(verificar_password_hash("ClaveRapida1", h))
        self.assertFalse(verificar_password_hash("ClaveRapida2", h))


class TempDBTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.engine = create_engine(
            f"sqlite:///{self.tmp_path / 'pruebas.db'}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self.session = self.Session()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _crear_usuario(
        self,
        username="admin",
        password="admin123",
        rol="admin",
        flag=False,
        legacy=False,
    ) -> Usuario:
        u = Usuario(
            username=username,
            nombre_completo="Usuario Prueba",
            rol=rol,
            activo=True,
            debe_cambiar_password=flag,
        )
        if legacy:
            u.password_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
        else:
            u.password_hash = hash_password(password, iteraciones=1000)
        self.session.add(u)
        self.session.commit()
        return u


class AutenticacionMigracionPerezosaTest(TempDBTestCase):

    def test_login_correcto_migra_hash_legacy_una_sola_vez(self):
        u = self._crear_usuario(legacy=True, flag=True)
        uid = u.id

        # Contraseña incorrecta no migra ni autentica.
        self.assertIsNone(autenticar_usuario(self.session, "admin", "incorrecta"))
        self.session.expire_all()
        actual = self.session.get(Usuario, uid)
        self.assertEqual(actual.password_hash, _LEGACY_ADMIN)
        self.assertTrue(actual.debe_cambiar_password)

        # Primer login correcto: reescribe a PBKDF2 y mantiene el flag.
        autenticado = autenticar_usuario(self.session, "ADMIN", "admin123")
        self.assertIsNotNone(autenticado)
        self.assertIsNotNone(_PBKDF2_600K.fullmatch(autenticado.password_hash))
        self.assertTrue(autenticado.debe_cambiar_password)
        self.assertFalse(autenticado.requiere_migracion_password())

        # El cambio quedó confirmado en disco (visible en otra sesión).
        otra = self.Session()
        try:
            fila = otra.get(Usuario, uid)
            self.assertEqual(fila.password_hash, autenticado.password_hash)
            self.assertTrue(fila.verificar_password("admin123"))
            self.assertTrue(fila.debe_cambiar_password)
        finally:
            otra.close()

        # Segundo login: el hash PBKDF2 no se vuelve a tocar (idempotente).
        hash_antes = autenticado.password_hash
        self.assertIsNotNone(autenticar_usuario(self.session, "admin", "admin123"))
        self.session.expire_all()
        self.assertEqual(self.session.get(Usuario, uid).password_hash, hash_antes)

    def test_login_con_pbkdf2_existente_no_modifica_hash(self):
        u = self._crear_usuario(legacy=False)
        hash_antes = u.password_hash
        self.assertIsNotNone(autenticar_usuario(self.session, "admin", "admin123"))
        self.session.expire_all()
        self.assertEqual(self.session.get(Usuario, u.id).password_hash, hash_antes)
        self.assertIsNone(autenticar_usuario(self.session, "admin", "mala"))


class MigracionFlagPasswordTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "legacy.db"
        self.backups = self.tmp_path / "respaldos"

    def tearDown(self):
        self.tmp.cleanup()

    def _crear_legacy(self):
        con = sqlite3.connect(str(self.db_path))
        try:
            con.executescript(
                """
                CREATE TABLE usuarios (
                    id INTEGER PRIMARY KEY,
                    username VARCHAR(50),
                    password_hash VARCHAR(64)
                );
                """
            )
            con.execute(
                "INSERT INTO usuarios (id, username, password_hash) VALUES (?, ?, ?)",
                (1, "admin", _LEGACY_ADMIN),
            )
            con.execute(
                "INSERT INTO usuarios (id, username, password_hash) VALUES (?, ?, ?)",
                (2, "cajero1", _LEGACY_OTRA),
            )
            con.execute(
                "INSERT INTO usuarios (id, username, password_hash) VALUES (?, ?, ?)",
                (3, "otro_admin", _LEGACY_ADMIN.upper()),
            )
            con.commit()
        finally:
            con.close()

    def test_migracion_respalda_marca_solo_admin123_y_es_idempotente(self):
        self._crear_legacy()
        engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        try:
            respaldo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNotNone(respaldo)
            self.assertTrue(Path(respaldo).exists())

            # El respaldo conserva el esquema previo (sin la columna nueva).
            copia = sqlite3.connect(str(respaldo))
            try:
                columnas_copia = {
                    r[1] for r in copia.execute("PRAGMA table_info(usuarios)")
                }
                self.assertNotIn("debe_cambiar_password", columnas_copia)
            finally:
                copia.close()

            con = sqlite3.connect(str(self.db_path))
            try:
                columnas = {
                    r[1] for r in con.execute("PRAGMA table_info(usuarios)")
                }
                self.assertIn("debe_cambiar_password", columnas)
                self.assertIn("qr_imagen", columnas)
                flags = dict(con.execute(
                    "SELECT username, debe_cambiar_password FROM usuarios"
                ).fetchall())
                self.assertEqual(
                    flags,
                    {"admin": 1, "cajero1": 0, "otro_admin": 1},
                )
                # La migración de esquema no reescribe los hashes.
                hashes = dict(con.execute(
                    "SELECT username, password_hash FROM usuarios"
                ).fetchall())
                self.assertEqual(hashes["admin"], _LEGACY_ADMIN)
                self.assertEqual(hashes["cajero1"], _LEGACY_OTRA)
            finally:
                con.close()

            # Segunda ejecución: sin cambios, sin error y sin otro respaldo.
            respaldos_antes = list(self.backups.iterdir())
            segundo = _migrar_esquema(
                engine, db_path=self.db_path, backup_dir=self.backups,
            )
            self.assertIsNone(segundo)
            self.assertEqual(len(list(self.backups.iterdir())), len(respaldos_antes))

            con = sqlite3.connect(str(self.db_path))
            try:
                flags2 = dict(con.execute(
                    "SELECT username, debe_cambiar_password FROM usuarios"
                ).fetchall())
                self.assertEqual(flags2, flags)
            finally:
                con.close()
        finally:
            engine.dispose()


class SeedPasswordInicialTest(unittest.TestCase):

    def test_seed_crea_admin_con_pbkdf2_y_cambio_obligatorio(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine(
                f"sqlite:///{Path(tmp) / 'seed.db'}",
                connect_args={"check_same_thread": False},
            )
            try:
                Base.metadata.create_all(engine)
                Session = sessionmaker(
                    bind=engine, autoflush=False, autocommit=False,
                    expire_on_commit=False,
                )
                _seed(Session())
                s = Session()
                try:
                    admin = s.query(Usuario).filter_by(username="admin").one()
                    self.assertEqual(admin.rol, "admin")
                    self.assertTrue(admin.debe_cambiar_password)
                    self.assertIsNotNone(
                        _PBKDF2_600K.fullmatch(admin.password_hash)
                    )
                    self.assertTrue(admin.verificar_password("admin123"))
                    self.assertFalse(admin.verificar_password("otra"))
                finally:
                    s.close()
            finally:
                engine.dispose()


class CambioPasswordValidacionTest(TempDBTestCase):

    def test_reglas_de_contrasena_nueva(self):
        u = self._crear_usuario(legacy=False, flag=True)
        with self.assertRaises(ValueError) as ctx:
            validar_password_nueva(u, "Corta1", "Corta1")
        self.assertIn("8", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            validar_password_nueva(u, "NuevaClave1", "NuevaClave2")
        self.assertIn("coinciden", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            validar_password_nueva(u, "NuevaClave1")
        self.assertIn("confirmar", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            validar_password_nueva(u, "admin123", "admin123")
        self.assertIn("inicial", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            cambiar_password_usuario(self.session, u, "admin123", "admin123")
        self.assertIn("inicial", str(ctx.exception))

    def test_no_puede_repetir_la_contrasena_actual(self):
        u = self._crear_usuario(password="ActualClave1", legacy=False, flag=False)
        with self.assertRaises(ValueError) as ctx:
            validar_password_nueva(u, "ActualClave1", "ActualClave1")
        self.assertIn("distinta de la actual", str(ctx.exception))

    def test_cambio_exitoso_actualiza_hash_y_quita_bandera(self):
        u = self._crear_usuario(legacy=False, flag=True)
        with patch.object(config, "PBKDF2_ITERACIONES", 1000):
            cambiar_password_usuario(
                self.session, u, "NuevaClave1", "NuevaClave1"
            )
            self.session.commit()
        self.session.expire_all()
        actual = self.session.get(Usuario, u.id)
        self.assertFalse(actual.debe_cambiar_password)
        self.assertTrue(actual.password_hash.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(actual.verificar_password("NuevaClave1"))
        self.assertFalse(actual.verificar_password("admin123"))


class CambioObligatorioFlujoTest(TempDBTestCase):

    def test_dialogo_obligatorio_valida_y_guarda(self):
        from ui.cambiar_password_dialog import CambiarPasswordDialog

        u = self._crear_usuario(legacy=False, flag=True)
        dlg = CambiarPasswordDialog(u, session_factory=self.Session)
        dlg.input_nueva.setText("admin123")
        dlg.input_confirmar.setText("admin123")
        with patch("ui.cambiar_password_dialog.QMessageBox.warning") as aviso:
            dlg._guardar()
        aviso.assert_called_once()
        self.assertNotEqual(dlg.result(), QDialog.Accepted)
        self.session.expire_all()
        self.assertTrue(self.session.get(Usuario, u.id).debe_cambiar_password)

        dlg.input_nueva.setText("NuevaClave1")
        dlg.input_confirmar.setText("NuevaClave1")
        with patch.object(config, "PBKDF2_ITERACIONES", 1000):
            dlg._guardar()
        self.assertEqual(dlg.result(), QDialog.Accepted)
        self.assertFalse(u.debe_cambiar_password)
        self.session.expire_all()
        actual = self.session.get(Usuario, u.id)
        self.assertFalse(actual.debe_cambiar_password)
        self.assertTrue(actual.verificar_password("NuevaClave1"))
        dlg.close()

    def test_login_no_continua_si_se_cancela_el_cambio_obligatorio(self):
        from ui.login_dialog import LoginDialog

        self._crear_usuario(legacy=False, flag=True)
        with patch("ui.login_dialog.SessionLocal", self.Session), \
             patch(
                 "ui.cambiar_password_dialog.solicitar_cambio_password_inicial",
                 return_value=False,
             ) as solicitud:
            dlg = LoginDialog()
            dlg._shake = lambda: None
            dlg.input_user.setText("admin")
            dlg.input_pass.setText("admin123")
            dlg._on_login()
            usuario = dlg.usuario_autenticado
            resultado = dlg.result()
            dlg.close()

        solicitud.assert_called_once()
        self.assertIsNone(usuario)
        self.assertNotEqual(resultado, QDialog.Accepted)

    def test_login_continua_cuando_se_cambia_la_contrasena_inicial(self):
        from ui.login_dialog import LoginDialog

        u = self._crear_usuario(legacy=False, flag=True)

        def cambiar_falso(usuario, parent=None, session_factory=None):
            usuario.debe_cambiar_password = False
            return True

        with patch("ui.login_dialog.SessionLocal", self.Session), \
             patch(
                 "ui.cambiar_password_dialog.solicitar_cambio_password_inicial",
                 side_effect=cambiar_falso,
             ) as solicitud:
            dlg = LoginDialog()
            dlg.input_user.setText("admin")
            dlg.input_pass.setText("admin123")
            dlg._on_login()
            usuario = dlg.usuario_autenticado
            resultado = dlg.result()
            dlg.close()

        solicitud.assert_called_once()
        self.assertIsNotNone(usuario)
        self.assertEqual(usuario.id, u.id)
        self.assertFalse(usuario.debe_cambiar_password)
        self.assertEqual(resultado, QDialog.Accepted)

    def test_auto_login_exige_cambio_si_bandera_activa(self):
        import main

        usuario = SimpleNamespace(username="admin", debe_cambiar_password=True)
        with patch(
            "ui.cambiar_password_dialog.solicitar_cambio_password_inicial",
            return_value=False,
        ) as solicitud:
            self.assertFalse(main.asegurar_cambio_password_inicial(usuario))
        solicitud.assert_called_once_with(usuario)

        with patch(
            "ui.cambiar_password_dialog.solicitar_cambio_password_inicial",
            return_value=True,
        ) as solicitud:
            self.assertTrue(main.asegurar_cambio_password_inicial(usuario))
        solicitud.assert_called_once_with(usuario)

        usuario_limpio = SimpleNamespace(username="cajero", debe_cambiar_password=False)
        with patch(
            "ui.cambiar_password_dialog.solicitar_cambio_password_inicial"
        ) as solicitud:
            self.assertTrue(main.asegurar_cambio_password_inicial(usuario_limpio))
        solicitud.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
