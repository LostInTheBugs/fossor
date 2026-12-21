import os
import bcrypt
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Response, Request
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature

router = APIRouter(prefix="/api", tags=["auth"])

SERIALIZER: URLSafeTimedSerializer | None = None
ACCESS_TOKEN_EXPIRE_MINUTES = 60
STAY_LOGGED_IN_DAYS = 30


def cookie_secure() -> bool:
    """``Secure`` sur le cookie de session quand l'app est derrière un proxy HTTPS.

    Désactivé par défaut : en HTTP direct, un cookie ``Secure`` ne serait jamais
    renvoyé par le navigateur et la connexion boucherait.  À activer dès que
    ``FOSSOR_COOKIE_SECURE=true`` et que l'accès passe par HTTPS.
    """
    return str(os.environ.get("FOSSOR_COOKIE_SECURE", "false")).strip().lower() in {
        "1", "true", "on", "yes"
    }


def session_cookie_options() -> dict:
    """Options du cookie de session (testables sans passer par une requête)."""
    return {
        "httponly": True,
        "samesite": "strict",
        "secure": cookie_secure(),
        "path": "/",
    }


def _get_data_dir() -> Path:
    """Return the data directory from env or default /data."""
    env_dir = os.environ.get("FOSSOR_DATA_DIR")
    if env_dir:
        p = Path(env_dir)
        if p.is_dir():
            return p
    p = Path("/data")
    if p.is_dir():
        return p
    return Path(__file__).resolve().parent.parent / "data"


def _load_or_create_serializer() -> URLSafeTimedSerializer:
    global SERIALIZER
    if SERIALIZER is not None:
        return SERIALIZER
    data_dir = _get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file = data_dir / "fossor_signing_key"
    if key_file.exists():
        key = key_file.read_text().strip()
    else:
        import secrets
        key = secrets.token_urlsafe(48)
        key_file.write_text(key)
        os.chmod(key_file, 0o600)
    SERIALIZER = URLSafeTimedSerializer(key)
    return SERIALIZER


def create_access_token(data: dict) -> str:
    """Create a signed token using itsdangerous TimestampSigner.

    The token payload contains only user data (e.g. sub).
    Expiry is enforced by itsdangerous TimestampSigner via max_age
    — no need for a hand-rolled 'exp' field.
    """
    s = _load_or_create_serializer()
    payload = data.copy()
    return s.dumps(payload)


def cookie_user(request: Request) -> str | None:
    """Utilisateur du **cookie de session** uniquement (jamais le contournement).

    Le coffre des wallets s'appuie dessus : l'authentification désactivée pour
    un réseau de confiance n'y donne aucun droit, la phrase maîtresse reste
    exigée quelle que soit l'IP.
    """
    token = request.cookies.get("fossor_session")
    if not token:
        return None
    s = _load_or_create_serializer()
    payload = None
    try:
        payload = s.loads(token, max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    except SignatureExpired:
        # Seul un cookie « rester connecté » dépasse l'heure de session.
        try:
            long_payload = s.loads(token, max_age=STAY_LOGGED_IN_DAYS * 86400)
            if long_payload.get("remember"):
                payload = long_payload
        except (SignatureExpired, BadSignature, ValueError):
            payload = None
    except (BadSignature, ValueError):
        payload = None
    if payload is None:
        return None
    return payload.get("sub")


def get_current_user(request: Request) -> str | None:
    """Session cookie, ou admin implicite sur un réseau de confiance.

    Quand l'authentification est désactivée et que la connexion **TCP** vient
    d'une adresse de la liste, la requête est traitée comme l'admin, sans
    cookie.  ``X-Forwarded-For`` n'est lu que si un proxy est déclaré : la
    décision vit dans :mod:`app.auth_settings`.
    """
    user = cookie_user(request)
    if user:
        return user
    from app import auth_settings

    if auth_settings.bypass_for_request(request):
        return "admin"
    return None


def require_login(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def admin_password_hash() -> str:
    """Hash du mot de passe admin : la base fait foi dès qu'un admin existe.

    ``FOSSOR_ADMIN_PASSWORD_HASH`` et ``FOSSOR_ADMIN_PASSWORD`` ne servent qu'à
    amorcer une base vide (premier démarrage) : l'admin est alors créé en base
    avec ce mot de passe.  Ensuite, un mot de passe changé dans l'interface
    reste le seul valable, même si la variable d'environnement est toujours
    définie dans le conteneur.
    """
    from app.models import User
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == "admin").first()
        if admin is not None:
            return admin.password_hash
        env_hash = os.environ.get("FOSSOR_ADMIN_PASSWORD_HASH")
        pw_env = os.environ.get("FOSSOR_ADMIN_PASSWORD")
        if not env_hash and not pw_env:
            raise HTTPException(status_code=500, detail="Admin user not found in database")
        admin = User(
            username="admin",
            password_hash=env_hash or hash_password(pw_env),
            is_admin=True,
        )
        db.add(admin)
        db.commit()
        return admin.password_hash
    finally:
        db.close()


@router.post("/login")
def login(
    request: Request,
    response: Response,
    username: str = Form(...),
    password: str = Form(...),
    remember: str = Form(""),
):
    admin_hash = admin_password_hash()
    if username == "admin" and verify_password(password, admin_hash):
        from app import auth_settings
        from app.database import SessionLocal

        days = auth_settings.DEFAULT_STAY_DAYS
        db = SessionLocal()
        try:
            days = auth_settings.read_settings(db)["stay_logged_in_days"]
        finally:
            db.close()
        stay = str(remember or "").strip().lower() in {"1", "true", "on", "yes"}
        token = create_access_token({"sub": "admin", "remember": stay})
        response.set_cookie(
            key="fossor_session",
            value=token,
            max_age=days * 86400 if stay else ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            **session_cookie_options(),
        )
        return {"ok": True, "message": "Connected"}
    raise HTTPException(status_code=401, detail="Invalid credentials")


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(key="fossor_session", path="/")
    return {"ok": True}
