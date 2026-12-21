import os
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase

_db_url: str | None = None


def _get_db_url() -> str:
    global _db_url
    if _db_url is None:
        _db_url = os.environ.get("DATABASE_URL", "sqlite:////data/fossor.db")
    return _db_url


def _make_engine():
    eng = create_engine(
        _get_db_url(),
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(eng, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # noqa: ANN001
        # « database is locked » : un lecteur (transaction de requête) bloquait
        # l'épinglage de la clé d'hôte écrit par une session distincte.  WAL
        # laisse le lecteur et l'écrivain coexister ; busy_timeout couvre le
        # reste au lieu d'échouer au bout de 5 s.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    return eng


def _make_session():
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


# Create engine/session lazily via a proxy approach
class _LazyEngine:
    """Proxy that creates the real engine on first use."""
    def __init__(self):
        self._engine = None
        self._session_factory = None

    @property
    def engine(self):
        if self._engine is None:
            self._engine = _make_engine()
        return self._engine

    @property
    def session_factory(self):
        if self._session_factory is None:
            self._session_factory = _make_session()
        return self._session_factory


_lazy = _LazyEngine()
engine = _lazy.engine
SessionLocal = _lazy.session_factory


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()



def _migrate_auto_launch_defaults():
    """auto_launch : GPU ET CPU par défaut, règle toujours livrée désactivée.

    La règle existante garde son état (Fred décide de l'activer) ; seuls la
    description et les deux drapeaux par défaut sont réalignés.
    """
    from app.models import Rule
    from app.rules import RULE_BY_ID

    spec = RULE_BY_ID.get("auto_launch")
    if spec is None:
        return
    with SessionLocal() as db:
        rule = db.get(Rule, "auto_launch")
        if rule is None:
            return
        changed = False
        if (rule.description or "") != spec["description"]:
            rule.description = spec["description"]
            changed = True
        params = dict(rule.params or {})
        # Seulement l'ancien couple de défauts (false/false) est réaligné : un
        # choix explicite de Fred (gpu=false, cpu=true…) survit au redémarrage.
        if not params or params == {"gpu": False, "cpu": False}:
            rule.params = {"gpu": True, "cpu": True}
            changed = True
        if changed:
            db.commit()


def _migrate_asic_login() -> None:
    """Colonnes de connexion IceRiver (§4.20, 2026.11.008)."""
    wanted = {
        "asic_user": "VARCHAR(80)",
        "asic_password_ref": "TEXT",
        "asic_cert_sha256": "VARCHAR(80)",
        "asic_scheme": "VARCHAR(10)",
    }
    with engine.begin() as conn:
        rows = conn.exec_driver_sql("PRAGMA table_info(machines)").fetchall()
        if not rows:
            # Première base : ``create_all`` crée la table complète ensuite.
            return
        existing = {row[1] for row in rows}
        for name, ddl in wanted.items():
            if name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE machines ADD COLUMN {name} {ddl}")


def _migrate_machine_watchdog_columns() -> None:
    """§10.1 : autorisation explicite du reboot et du power cycle par machine."""
    _add_column_if_missing("machines", "watchdog_reboot_ok", "watchdog_reboot_ok BOOLEAN NOT NULL DEFAULT 0")
    _add_column_if_missing("machines", "watchdog_power_ok", "watchdog_power_ok BOOLEAN NOT NULL DEFAULT 0")


def _migrate_machine_hiveos_column() -> None:
    """§4.1 ter / 3e : dernière sonde HiveOS masquée, par machine."""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(machines)")}
        if "hiveos_json" not in columns:
            conn.exec_driver_sql("ALTER TABLE machines ADD COLUMN hiveos_json TEXT")


def _migrate_miner_tty_wrapper():
    """Option ``tty_wrapper`` des profils (SRBMiner sans TTY → SIGSEGV)."""
    _add_column_if_missing(
        "miner_profiles", "tty_wrapper", "tty_wrapper BOOLEAN NOT NULL DEFAULT 0"
    )


def _migrate_machine_name_typo():
    """« Ryen-5-3600 » → « Ryzen-5-3600 » : coquille de saisie, idempotente.

    Seul le nom **exact** est réécrit : une machine renommée à la main garde son
    nom, et un second démarrage ne change plus rien.
    """
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE machines SET name = 'Ryzen-5-3600' WHERE name = 'Ryen-5-3600'"
        )


def _migrate_miner_binary_columns():
    """Binaire fourni par Fossor et wallet de pool (profil mineur)."""
    _add_column_if_missing("miner_profiles", "api_kind", "api_kind VARCHAR(20) NOT NULL DEFAULT ''")
    _add_column_if_missing("miner_profiles", "binary_source", "binary_source VARCHAR(10) NOT NULL DEFAULT 'url'")
    _add_column_if_missing("miner_profiles", "binary_stored", "binary_stored VARCHAR(300) NOT NULL DEFAULT ''")
    _add_column_if_missing("miner_profiles", "binary_size", "binary_size INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing("miner_profiles", "wallet_mode", "wallet_mode VARCHAR(16) NOT NULL DEFAULT 'file'")
    _add_column_if_missing("miner_profiles", "binary_kind", "binary_kind VARCHAR(10) NOT NULL DEFAULT ''")
    _add_column_if_missing("miner_profiles", "worker", "worker VARCHAR(32) NOT NULL DEFAULT ''")
    # Gouverneur CPU « performance » au démarrage (postmigration athlon).
    _add_column_if_missing("miner_profiles", "cpu_governor", "cpu_governor BOOLEAN NOT NULL DEFAULT 0")


def _migrate_spec_vm_hashrate_columns():
    """Hashrate relevé dans la VM, visible par la campagne, le tableau de bord et le Suivi."""
    _add_column_if_missing("spec_vms", "hashrate_hs", "hashrate_hs FLOAT")
    _add_column_if_missing("spec_vms", "hashrate_source", "hashrate_source VARCHAR(60) NOT NULL DEFAULT ''")
    _add_column_if_missing("spec_vms", "hashrate_at", "hashrate_at VARCHAR(40)")


def _seed_rules():
    """§4.8 : les règles par défaut existent dès le premier démarrage.

    Fait ici, et non dans un GET : une lecture ne crée jamais de ligne.
    """
    from app.rules import seed_rules

    db = SessionLocal()
    try:
        seed_rules(db)
    finally:
        db.close()


def _ensure_model_columns():
    """Ajoute à la base SQLite toute colonne du modèle qui lui manque.

    Filet de sécurité placé avant les migrations de données de ``init_db`` :
    celles-ci interrogent le modèle complet (colonnes de la version courante
    comprises) et la moindre colonne ajoutée plus loin dans la liste faisait
    échouer le démarrage sur une base de la version précédente —
    ``no such column: devices.occupied_by`` en 2026.11.023 — alors que les
    tests partent d'une base créée par ``create_all``, donc toujours à jour.

    Les colonnes ``NOT NULL`` sans valeur par défaut restent du ressort des
    migrations explicites : SQLite ne sait pas les ajouter à une table peuplée.
    """
    import sqlite3

    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return
    db_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in Base.metadata.sorted_tables:
            if table.name not in tables:
                continue
            have = {
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table.name}")').fetchall()
            }
            for column in table.columns:
                if column.name in have:
                    continue
                suffix = ""
                default = getattr(column.server_default, "arg", None)
                # DEFAULT doit être un littéral SQL : une chaîne nue
                # (server_default="") produisait « NOT NULL DEFAULT » et SQLite
                # répondait « incomplete input » (incident 2026.11.041).
                if isinstance(default, bool):
                    default_sql = "1" if default else "0"
                elif isinstance(default, str):
                    default_sql = "'" + default.replace("'", "''") + "'"
                elif isinstance(default, (int, float)):
                    default_sql = str(default)
                elif default is not None:
                    # text("CURRENT_TIMESTAMP") : expression SQL, telle quelle.
                    default_sql = getattr(default, "text", str(default))
                else:
                    default_sql = None
                if default_sql is not None:
                    suffix = f" NOT NULL DEFAULT {default_sql}"
                elif not column.nullable:
                    continue
                type_sql = column.type.compile(dialect=engine.dialect)
                conn.execute(
                    f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {type_sql}{suffix}'
                )
        conn.commit()
    except sqlite3.OperationalError as exc:
        # Bases en lecture seule (ou verrouillées) : message explicite plutôt
        # qu'une erreur SQL perdue dans une requête ORM plus loin.
        raise RuntimeError(f"schéma SQLite non migrable ({db_path}) : {exc}") from exc
    finally:
        conn.close()


def init_db():
    _migrate_asic_login()
    Base.metadata.create_all(bind=engine)
    # Avant la première requête ORM : les migrations de données qui suivent
    # interrogent le modèle complet, colonnes de la version courante comprises.
    _ensure_model_columns()
    _ensure_admin()
    _seed_rules()
    _migrate_auto_launch_defaults()
    _migrate_host_key_public_column()
    _migrate_machine_uuid_column()
    _migrate_device_integrated_column()
    _migrate_wallet_pool_host_column()
    _migrate_machine_power_columns()
    _migrate_boost_pool_defaults()
    _migrate_machine_default_miner_column()
    _migrate_device_occupied_external_column()
    _migrate_machine_external_miners_column()
    _migrate_coin_pool_hosts_column()
    _migrate_machine_status_api_error_column()
    _migrate_machine_status_cpu_json_column()
    _migrate_machine_status_profiles_json_column()
    _migrate_device_psu_columns()
    _migrate_device_occupancy_columns()
    _migrate_device_psu_split_meaning()
    _migrate_machine_os_detected_column()
    _migrate_device_role_columns()
    _migrate_asic_columns()
    _migrate_campaign_execution_mode()
    _migrate_machine_hiveos_column()
    _migrate_machine_fossor_host_column()
    _migrate_machine_simulation_column()
    _migrate_machine_watchdog_columns()
    _migrate_spec_vm_pve_columns()
    _migrate_miner_binary_columns()
    _migrate_miner_tty_wrapper()
    _migrate_miner_profile_kind()
    _migrate_machine_name_typo()
    _migrate_spec_vm_hashrate_columns()
    _migrate_campaign_analysis_id()
    _migrate_mined_campaign_events()


def _migrate_spec_vm_pve_columns():
    """Add spec_vms.vmid / hypervisor — VM jetable Proxmox (§4.6, pve-campagnes)."""
    _add_column_if_missing("spec_vms", "hypervisor", "hypervisor VARCHAR(12) NOT NULL DEFAULT 'libvirt'")
    _add_column_if_missing("spec_vms", "vmid", "vmid INTEGER")


def _migrate_machine_fossor_host_column():
    """§4.17 : marque la machine qui héberge Fossor (aucune coupure permise)."""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(machines)")}
        if "fossor_host" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE machines ADD COLUMN fossor_host INTEGER NOT NULL DEFAULT 0"
            )


def _migrate_machine_simulation_column():
    """Préprod : verrou de simulation par machine (0 = héritée du global)."""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(machines)")}
        if "simulation_disabled" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE machines ADD COLUMN simulation_disabled INTEGER NOT NULL DEFAULT 0"
            )


def _migrate_asic_columns():
    """§4.20 : type de machine ASIC et état lu par les pilotes (JSON)."""
    wanted = {
        "machines": {
            "machine_kind": "VARCHAR(10) NOT NULL DEFAULT 'host'",
            "asic_driver": "VARCHAR(20)",
            "asic_model": "VARCHAR(80)",
            "asic_expected_hashrate_hs": "FLOAT",
            "asic_power_w": "FLOAT",
        },
        "machine_status": {"asic_json": "TEXT"},
    }
    with engine.begin() as conn:
        for table, columns in wanted.items():
            existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _migrate_machine_os_detected_column():
    """§4.1 ter : ``os_kind`` (choisi) vs ``os_kind_detected`` (OS réel).

    Les machines créées avant le champ n'ont pas de type choisi distinct :
    leur ``os_kind`` a toujours été écrit par la détection, il devient donc la
    valeur détectée — aucune bannière rétroactive, et le type choisi reste
    modifiable par « Appliquer le préréglage ».
    """
    with engine.begin() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(machines)")}
        if "os_kind_detected" not in columns:
            conn.exec_driver_sql("ALTER TABLE machines ADD COLUMN os_kind_detected VARCHAR(20)")
        conn.exec_driver_sql(
            "UPDATE machines SET os_kind_detected = os_kind WHERE os_kind_detected IS NULL"
        )


def _migrate_coin_pool_hosts_column():
    """Add coins.pool_hosts (§4.6, 003-c2) and seed the known coins.

    A miner's coin is inferred from its pool host; the catalogue owns the
    mapping so it can be edited without a new release.
    """
    import json
    import sqlite3

    _add_column_if_missing(
        "coins", "pool_hosts", "pool_hosts JSON NOT NULL DEFAULT '[]'"
    )
    db_path = _sqlite_path()
    if not db_path:
        return
    seeds = {
        "PRL": ["pearl.luckypool.io", "pearl"],
        "KSH": ["korsh.luckypool.io", "korsh"],
        "WAM": ["wamcoin.luckypool.io", "wamcoin", "wam"],
    }
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT ticker, pool_hosts FROM coins").fetchall()
        for ticker, stored in rows:
            hosts = seeds.get(str(ticker).upper())
            if not hosts:
                continue
            try:
                current = json.loads(stored or "[]")
            except (TypeError, ValueError):
                current = []
            if not current:
                conn.execute(
                    "UPDATE coins SET pool_hosts = ? WHERE ticker = ?",
                    (json.dumps(hosts), ticker),
                )
        conn.commit()
    finally:
        conn.close()


def _migrate_campaign_execution_mode():
    """Add campaigns.execution_mode (§4.6, étape 3c) — défaut « host »."""
    _add_column_if_missing(
        "campaigns",
        "execution_mode",
        "execution_mode VARCHAR(10) NOT NULL DEFAULT 'host'",
    )


def _migrate_miner_profile_kind():
    """Profil « pool » ou « solo » : type, démon, datadir, workers (§4.5)."""
    _add_column_if_missing("miner_profiles", "kind", "kind VARCHAR(10) NOT NULL DEFAULT 'pool'")
    _add_column_if_missing(
        "miner_profiles", "node_binary", "node_binary VARCHAR(200) NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        "miner_profiles", "datadir", "datadir VARCHAR(200) NOT NULL DEFAULT ''"
    )
    _add_column_if_missing("miner_profiles", "workers", "workers INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(
        "miner_profiles", "mining_cmdline", "mining_cmdline TEXT NOT NULL DEFAULT ''"
    )


def _migrate_campaign_analysis_id():
    """Add campaigns.analysis_id (§4.9/§5.4) — analyse Hermes d'origine."""
    _add_column_if_missing("campaigns", "analysis_id", "analysis_id INTEGER")


def _migrate_mined_campaign_events():
    """Add mined_campaigns.events — prolongations et notes (parité mining.html)."""
    _add_column_if_missing("mined_campaigns", "events", "events JSON")


def _migrate_machine_status_api_error_column():
    """Add machine_status.api_error — miner API unreachable (§4.6, 003-c2)."""
    _add_column_if_missing("machine_status", "api_error", "api_error TEXT")


def _migrate_machine_status_cpu_json_column():
    """Add machine_status.cpu_json — état du CPU et hashrate CPU (003-c7)."""
    _add_column_if_missing("machine_status", "cpu_json", "cpu_json TEXT")


def _migrate_machine_status_profiles_json_column():
    """Add machine_status.profiles_json — état par profil de minage (2026.11)."""
    _add_column_if_missing("machine_status", "profiles_json", "profiles_json TEXT")


def _migrate_machine_default_miner_column():
    """Add machines.default_miner_profile_id (§4.5, étape 3a)."""
    _add_column_if_missing(
        "machines", "default_miner_profile_id", "default_miner_profile_id INTEGER"
    )


def _migrate_device_integrated_column():
    """Add devices.integrated (iGPU / BMC GPU, never mined by default)."""
    import sqlite3

    db_path = _sqlite_path()
    if not db_path:
        return
    conn = sqlite3.connect(db_path)
    try:
        col_names = [c[1] for c in conn.execute("PRAGMA table_info(devices)").fetchall()]
        if col_names and "integrated" not in col_names:
            conn.execute(
                "ALTER TABLE devices ADD COLUMN integrated BOOLEAN NOT NULL DEFAULT 0"
            )
            conn.commit()
    finally:
        conn.close()


def _add_column_if_missing(table: str, column: str, ddl: str) -> None:
    """SQLite ``ALTER TABLE`` guarded by ``PRAGMA table_info``."""
    import sqlite3

    db_path = _sqlite_path()
    if not db_path:
        return
    conn = sqlite3.connect(db_path)
    try:
        cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if cols and column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
            conn.commit()
    finally:
        conn.close()


def _migrate_wallet_pool_host_column():
    """Add wallets.pool_host (Luckypool per-coin subdomain, §4.16)."""
    _add_column_if_missing("wallets", "pool_host", "pool_host VARCHAR(80) NOT NULL DEFAULT ''")


def _migrate_machine_power_columns():
    """Add machines.cpu_power_w / platform_power_w (§4.15)."""
    _add_column_if_missing("machines", "cpu_power_w", "cpu_power_w FLOAT")
    _add_column_if_missing(
        "machines", "platform_power_w", "platform_power_w FLOAT NOT NULL DEFAULT 50"
    )


def _migrate_device_role_columns():
    """§4.19 : rôle de chaque device, pool de boost, token par défaut du device.

    Les devices existants passent à ``default_and_spec`` : le comportement des
    campagnes ne change pas pour eux, seul le réglage devient explicite.
    """
    _add_column_if_missing(
        "devices", "role", "role VARCHAR(20) NOT NULL DEFAULT 'default_and_spec'"
    )
    _add_column_if_missing(
        "devices", "boost_pool", "boost_pool BOOLEAN NOT NULL DEFAULT 0"
    )
    _add_column_if_missing("devices", "default_token_id", "default_token_id INTEGER")


def _migrate_boost_pool_defaults():
    """§10.3 : par défaut, **tous** les GPU des rigs HiveOS sont dans le pool.

    Les autres machines (athlon, Ryzen) restent hors pool tant que Fred ne
    coche pas leurs GPU : la migration ne les touche jamais.
    """
    from app.models import Device, Machine

    db = SessionLocal()
    try:
        hive_ids = [
            row.id
            for row in db.query(Machine).all()
            if str(getattr(row, "os_kind", "")) == "hiveos"
        ]
        if not hive_ids:
            return
        changed = 0
        for device in db.query(Device).filter(Device.machine_id.in_(hive_ids), Device.kind == "gpu").all():
            if device.integrated or not device.present or not device.enabled_for_mining:
                continue
            if not device.boost_pool:
                device.boost_pool = True
                changed += 1
        if changed:
            db.commit()
    finally:
        db.close()


def _migrate_device_occupied_external_column():
    """Add devices.occupied_external — GPU occupied by external miner (§4.24)."""
    _add_column_if_missing(
        "devices",
        "occupied_external",
        "occupied_external BOOLEAN NOT NULL DEFAULT 0",
    )


def _migrate_machine_external_miners_column():
    """Add machines.external_miners — last external miners seen (§2.6)."""
    _add_column_if_missing(
        "machines",
        "external_miners",
        "external_miners TEXT",
    )


def _sqlite_path() -> str | None:
    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return None
    path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    return path if os.path.exists(path) else None


def _migrate_machine_uuid_column():
    """Add machines.uuid and backfill UUID4 on existing rows (cluster prep, §4.11)."""
    import sqlite3
    import uuid as uuid_lib

    db_path = _sqlite_path()
    if not db_path:
        return
    conn = sqlite3.connect(db_path)
    try:
        col_names = [c[1] for c in conn.execute("PRAGMA table_info(machines)").fetchall()]
        if "uuid" not in col_names:
            conn.execute("ALTER TABLE machines ADD COLUMN uuid VARCHAR(36)")
        rows = conn.execute(
            "SELECT id FROM machines WHERE uuid IS NULL OR uuid = ''"
        ).fetchall()
        for (machine_id,) in rows:
            conn.execute(
                "UPDATE machines SET uuid = ? WHERE id = ?",
                (str(uuid_lib.uuid4()), machine_id),
            )
        conn.commit()
    finally:
        conn.close()


def _migrate_host_key_public_column():
    """Add host_key_public column if it doesn't exist (SQLite migration)."""
    import os
    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return
    from sqlalchemy import text
    db_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if not os.path.exists(db_path):
        return
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        cols = conn.execute(
            "PRAGMA table_info(machines)"
        ).fetchall()
        col_names = [c[1] for c in cols]
        if "host_key_public" not in col_names:
            conn.execute(
                "ALTER TABLE machines ADD COLUMN host_key_public TEXT"
            )
            conn.commit()
    finally:
        conn.close()


def reset_engine():
    """Reset the engine to pick up a new DATABASE_URL (for tests)."""
    global _db_url
    _db_url = None
    _lazy._engine = None
    _lazy._session_factory = None


def _ensure_admin():
    """Create the admin user if none exists (first start) from the environment.

    La base fait foi ensuite : cet amorçage ne s'applique que si aucun admin
    n'existe.  ``FOSSOR_ADMIN_PASSWORD_HASH`` est préféré au mot de passe en
    clair quand il est défini.
    """
    from app.models import User
    from app.auth import hash_password

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        if admin is None:
            env_hash = os.environ.get("FOSSOR_ADMIN_PASSWORD_HASH")
            pw = os.environ.get("FOSSOR_ADMIN_PASSWORD")
            if env_hash or pw:
                admin = User(
                    username="admin",
                    password_hash=env_hash or hash_password(pw),
                    is_admin=True,
                )
                db.add(admin)
                db.commit()
    finally:
        db.close()


def _migrate_device_psu_columns():
    """Add devices.psu_id/psu2_id/split_w (§4.2 bis)."""
    import os
    import sqlite3

    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return
    db_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(devices)").fetchall()]
        for name, ddl in (("psu_id", "INTEGER"), ("psu2_id", "INTEGER"), ("split_w", "FLOAT")):
            if name not in cols:
                conn.execute(f"ALTER TABLE devices ADD COLUMN {name} {ddl}")
        conn.commit()
    finally:
        conn.close()


def _migrate_device_occupancy_columns():
    """2026.11.023-bis : devices.occupied_by / occupied_campaign_id.

    ``occupied_external`` ne distingue plus « mineur hors Fossor » de « unité
    Fossor » : les deux étaient confondus depuis que les unités tournent sous
    le compte ``fossor`` (021).  Deux colonnes portent l'origine, et seule
    ``external`` bloque.
    """
    import os
    import sqlite3

    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return
    db_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(devices)").fetchall()]
        for name, ddl in (("occupied_by", "VARCHAR(20)"), ("occupied_campaign_id", "INTEGER")):
            if name not in cols:
                conn.execute(f"ALTER TABLE devices ADD COLUMN {name} {ddl}")
        conn.commit()
    finally:
        conn.close()


def _migrate_device_psu_split_meaning():
    """2026.11.004-c5 : une seconde PSU seule devient la PSU de la carte.

    Le formulaire permettait de choisir une PSU dans le second menu sans rien
    dans le premier : la base gardait ``psu_id`` NULL et ``psu2_id`` renseigné,
    puis toute la charge partait sur la PSU par défaut avec l'étiquette
    « slot/riser ».  La répartition slot/riser exige les deux : on remonte la
    seconde PSU en première et on efface la part.
    """
    import os
    import sqlite3

    db_url = _get_db_url()
    if not db_url.startswith("sqlite"):
        return
    db_path = db_url.replace("sqlite:///", "").replace("sqlite://", "")
    if not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(devices)").fetchall()}
        if not {"psu_id", "psu2_id", "split_w"} <= cols:
            return
        conn.execute(
            "UPDATE devices SET psu_id = psu2_id, psu2_id = NULL, split_w = NULL "
            "WHERE psu_id IS NULL AND psu2_id IS NOT NULL"
        )
        conn.commit()
    finally:
        conn.close()
