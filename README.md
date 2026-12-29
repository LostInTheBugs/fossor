# Fossor

Mining fleet management — inventory, hardware detection, and pilotage of mining machines.

**Version:** [2026.11.020-dev](https://github.com/LostInTheBugs/fossor/releases) ·
[All releases](https://github.com/LostInTheBugs/fossor/releases) ·
[Container image](https://github.com/LostInTheBugs/fossor/pkgs/container/fossor)

## Description

Fossor (ex-MineCtl) replaces the ad-hoc `mining.html` dashboard with an application
that keeps the fleet inventory, connects to each machine, and records every action.

## Fonctionnalités

- **Inventaire des machines** — nom, hôte, port et utilisateur SSH, authentification par
  clé ou mot de passe, indicateur sudo, type d'OS, usage minage. Les secrets (mot de
  passe, clé, clé d'API) sont chiffrés au repos avec `FOSSOR_MASTER_KEY` et ne sortent
  jamais de l'API : les réponses ne portent que `has_secret` / `has_api_key`.
- **SSH durci** — l'empreinte de la clé d'hôte est lue et épinglée **avant** tout envoi
  d'identifiant, `known_hosts` impose la clé épinglée pendant la poignée de main, et les
  commandes distantes sont restreintes à une liste blanche (pas de shell ad hoc).
- **Détection matériel** — une commande en lecture seule par machine renvoie l'inventaire
  CPU/GPU (modèle, VRAM, bus PCI, UUID NVIDIA, pilote, hôte KVM/PVE) ; un parseur pur
  alimente la table `devices`. La re-détection est idempotente : GPU rapprochés par bus
  PCI normalisé puis par UUID NVIDIA, device disparu conservé en `present = false`,
  choix `enabled_for_mining` préservés.
- **Choix par device** — les GPU intégrés sont signalés et proposés décochés par défaut ;
  l'usage de la machine (`cpu` / `gpu` / `both` / `none`) est recalculé à chaque
  changement.
- **Export/import de configuration** — JSON versionné avec des `uuid` stables ; les
  secrets sont chiffrés par une **phrase** au choix (PBKDF2-SHA256, 600 000 itérations,
  sel aléatoire, Fernet), jamais par la clé maître. L'import affiche un aperçu
  (`dry_run`), fusionne ou remplace, écrit une sauvegarde dans
  `<FOSSOR_DATA_DIR>/backups/` avant toute écriture, et n'exporte ni le jeton entrant ni
  la clé maître.
- **Vérification des nouvelles versions** — interrogation des releases GitHub (ETag,
  rate limit, intervalle réglable) et bandeau reprenant les notes de toutes les versions
  manquées.
- **Écran Analyse IA** — fournisseurs compatibles OpenAI principal et secours avec
  pré-réglages, sonde « Tester » réelle (latence, modèle, extraction), et jeton entrant
  Hermes stocké haché, affiché une seule fois, protégé par `require_hermes_token`.
- **Journal d'audit** — connexions, modifications de machines, détections et écritures de
  configuration, secrets masqués.
- **Conteneur non root** — l'image tourne en `fossor` (uid 1000) ; `/data` appartient à
  cet utilisateur.

## Installation

### Image Docker (recommandé)

```bash
docker run -d --name fossor \
  -p 127.0.0.1:8008:8008 \
  -v "$PWD/data:/data" \
  -e FOSSOR_MASTER_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  -e FOSSOR_ADMIN_PASSWORD='change-me' \
  ghcr.io/lostinthebugs/fossor:latest
```

Ou avec Compose (construit depuis les sources) :

```bash
cp .env.example .env      # renseigner les deux secrets
docker compose up -d
```

L'interface écoute sur `http://localhost:8008` : `/` est la page de connexion, et
`/machines`, `/settings`, `/audit` exigent une session. `FOSSOR_ADMIN_PASSWORD` n'est lu
qu'au **premier** démarrage, pour créer le compte admin ; il est ensuite haché en base et
les changements se font depuis l'application.

### Développement

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8008
```

## Variables d'environnement

| Variable | Description | Défaut |
|----------|-------------|--------|
| `FOSSOR_MASTER_KEY` | Clé Fernet chiffrant les secrets stockés. **Obligatoire.** La changer invalide tous les secrets en base. | *(requise)* |
| `FOSSOR_ADMIN_PASSWORD` | Mot de passe admin, lu au premier démarrage seulement puis haché en base. | *(requis au 1er démarrage)* |
| `FOSSOR_DATA_DIR` | Répertoire de la base SQLite et des sauvegardes de configuration. | `/data` |
| `FOSSOR_PORT` | Port de l'hôte publié vers le 8008 du conteneur (Compose uniquement). | `8008` |
| `FOSSOR_BIND` | Adresse d'écoute publiée par Compose : `127.0.0.1` par défaut (boucle locale, proxy TLS devant) ; `0.0.0.0` ou l'IP précise de l'hôte pour exposer sur le LAN. | `127.0.0.1` |
| `FOSSOR_AGENT_PORT` | Port de l'hôte publié pour les agents (HTTPS). | `8009` |
| `FOSSOR_AGENT_BIND` | Adresse d'écoute publiée pour les agents. | valeur de `FOSSOR_BIND` |
| `FOSSOR_AGENT_LISTEN` | Adresse d'écoute interne des agents (installation sans Docker) ; `off` la désactive. | `0.0.0.0` |
| `FOSSOR_COOKIE_SECURE` | Ajoute `Secure` au cookie de session (proxy HTTPS). | `false` |
| `FOSSOR_UPDATE_CHECK_INTERVAL` | Secondes entre deux vérifications des releases GitHub ; `0` désactive la vérification de fond. | `3600` |
| `DATABASE_URL` | Chaîne de connexion SQLAlchemy. | `sqlite:////data/fossor.db` |

### Accès depuis le LAN

Par défaut, Compose ne publie le port que sur la boucle locale de l'hôte (`127.0.0.1`) :
seul un proxy TLS ou un tunnel local l'atteint. Pour utiliser Fossor depuis le réseau
local, ajouter dans `.env` :

```
FOSSOR_BIND=0.0.0.0        # toutes les interfaces, ou l'IP précise de l'hôte
```

puis `docker compose up -d fossor`. Ne jamais exposer sur Internet sans HTTPS
(`FOSSOR_COOKIE_SECURE=true` derrière le proxy).

## Agents

Un agent installé sur une machine Linux envoie ses relevés à Fossor. La machine doit
joindre Fossor sur le port 8009 ; elle n'ouvre elle-même aucun port. Il faut systemd et
Python 3.8 ou plus récent. Les ASIC n'ont pas d'agent.

- **Depuis Fossor** : Machines → « Installer l'agent » (accès SSH préparé requis).
- **Depuis la machine** : Machines → « Installer depuis la machine » donne la commande.
  Sans jeton, comparez le code affiché des deux côtés avant d'approuver.

Sur la machine : `systemctl status fossor-agent`, `journalctl -u fossor-agent`, et
`sudo python3 /usr/local/lib/fossor-agent/fossor-agent.pyz uninstall` pour le retirer.

Sécurité : l'agent n'exécute aucune commande reçue du réseau et vérifie l'empreinte du
certificat de Fossor avant tout envoi. Son compte n'est ni root ni sudo, mais il reçoit
`CAP_DAC_READ_SEARCH` et `CAP_SYS_PTRACE`, nécessaires pour lire les journaux des mineurs
lancés par root. Ce sont des droits étendus : il peut lire tout fichier de la machine.
Changer `FOSSOR_MASTER_KEY` rend la clé TLS illisible et arrête l'écoute des agents.

## API

Toutes les routes `/api` exigent le cookie de session, sauf `/api/version`, `/api/login`
et le groupe `/api/hermes/*`, authentifié par le jeton entrant Hermes
(`Authorization: Bearer ...`) — prévu pour les routes de contexte, d'analyse et de
proposition de l'étape 4.

| Groupe | Objet |
|--------|-------|
| `/api/machines` | CRUD, test de connexion, détection matériel, liste des devices, réinitialisation de la clé d'hôte |
| `/api/devices/{uuid}` | Activer/désactiver un device pour le minage |
| `/api/config` | Export et import de la configuration (aperçu, fusion/remplacement) |
| `/api/config/ai` | Fournisseurs IA, sonde « Tester », jeton entrant |
| `/api/update` | État de la version et vérification manuelle des releases |
| `/api/audit-log` | Journal d'audit |
| `/api/hermes` | Points d'entrée machine (jeton Bearer) |

## Données et sauvegardes

`FOSSOR_DATA_DIR` contient `fossor.db` et `backups/config-<horodatage>.json`, écrit avant
tout import modifiant la configuration. Base et sauvegardes sont créées en uid 1000 dans
le conteneur : un montage `./data` reste lisible sans root.

## Mise à jour

### Docker — deux services

`docker-compose.yml` déclare deux services :

* **`fossor`** — l'application. Elle **n'a pas** accès au socket Docker : elle est
  donc incapable de recréer son propre conteneur.
* **`fossor-updater`** — le compagnon, seul à monter `/var/run/docker.sock`
  (groupe `DOCKER_GID`, à renseigner : `DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)`).
  Il n'expose aucun port et n'exécute que quatre choses : `docker pull
  <image>:<tag>`, la réécriture de `FOSSOR_IMAGE_TAG` dans le `.env` du projet,
  `docker compose up -d fossor`, et la lecture de `GET http://fossor:8008/api/version`.
  Tout le reste est refusé et journalisé (tag hors `ANNEE.MOIS.NNN[-cN]`, image
  différente de celle configurée).

Le dialogue passe par des fichiers dans `data/update/`, sans API réseau :

| fichier | écrit par | contenu |
|---|---|---|
| `request.json` | Fossor | `{"target", "image", "requested_at", "nonce"}` |
| `status.json` | l'updater | `state` (`idle`, `pulling`, `backing_up`, `switching`, `health_check`, `done`, `rolled_back`, `failed`), `from`, `to`, `step`, `message`, horodatages, `heartbeat_at` |
| `history.jsonl` | l'updater | une ligne par transition, plus les refus |

Le compagnon scrute `request.json` toutes les 10 s et publie un battement de
cœur : c'est lui qui indique à l'écran Configuration → Mise à jour que le
service est présent. Sans lui (installation sans service compagnon), le bouton
« Mettre à jour » est grisé et un bandeau explique pourquoi.

### Déroulé d'une mise à jour

1. Fossor sauvegarde **avant** de demander : `data/backups/pre-<cible>-<horodatage>/`
   avec `fossor.db` (copie cohérente par l'API `sqlite3.backup`, pas un `cp` d'un
   fichier vivant) et `config.json` (export de configuration sans secret).
2. L'updater tire l'image, vérifie que la sauvegarde existe, note le tag courant,
   réécrit `FOSSOR_IMAGE_TAG` puis recrée le service `fossor`.
3. Contrôle de santé : `/api/version` doit annoncer la cible en 120 s maximum.
4. En cas d'échec : retour à l'ancien tag, recréation, et si la version fautive a
   migré le schéma, la base sauvegardée est restaurée — l'updater ne peut pas
   écrire dans `/data` (monté en lecture seule), il recrée donc le service avec
   `FOSSOR_RESTORE_BACKUP=<sauvegarde>` et `docker-entrypoint.sh` remet la base en
   place avant que l'ancien code ne l'ouvre. État final : `rolled_back`.

### Mise à jour automatique

Désactivée par défaut. Une fois activée (Configuration → Mise à jour), la demande
est déposée seulement dans la plage horaire configurée — `03:00`–`05:00`
Europe/Paris par défaut, une plage qui traverse minuit (`22:00`–`02:00`) est
acceptée. Une même cible n'est pas retentée avant 6 h. La sauvegarde, le contrôle
de santé et le retour arrière sont identiques à la mise à jour manuelle.

### Installation native

Hors périmètre de cette étape : `install.sh` et la mise à jour par archive de
release (empreinte, nouveau venv, bascule de lien symbolique, redémarrage du
service) restent à faire. Le bouton de mise à jour est alors grisé, avec le
bandeau « service fossor-updater absent ».

## Notes de sécurité

- Les secrets sont chiffrés par `FOSSOR_MASTER_KEY` ; l'API n'expose que `has_secret` /
  `has_api_key`.
- Les clés d'hôte sont épinglées au premier contact : n'utiliser « Réinitialiser la clé
  d'hôte » qu'après avoir vérifié que l'empreinte a réellement changé (réinstallation,
  nouveau disque).
- **Ne pas exposer l'application sur Internet sans HTTPS.** Le cookie de session n'est
  `Secure` que si `FOSSOR_COOKIE_SECURE=true` ; en HTTP direct, la session circule en clair.
- Les ASIC sont joints en HTTPS avec **épinglage du certificat** : l'empreinte vérifiée
  est celle de la connexion qui porte la requête (contexte TLS limité à ce certificat),
  pas celle d'une connexion de diagnostic séparée.
- L'updater peut recevoir le socket Docker brut. L'option `docker-socket-proxy`
  (désactivée par défaut) le remplace par un proxy qui n'ouvre que les appels nécessaires ;
  elle ne rend pas un conteneur compromis inoffensif pour autant.
- Les adresses d'exemple utilisent la plage de documentation `192.0.2.0/24`.

## État du dépôt

```
.
├── app/                     # FastAPI : auth, secrets, SSH, détection, IA, veille, VM
│   └── routers/             # auth, machines, devices, config, ai, update, hermes, vms…
├── static/                  # pages HTML/CSS/JS (aucun CDN)
├── tests/                   # pytest (unit/API, intégration SSH) et tests/e2e (Playwright)
├── updater/                 # compagnon de mise à jour (socket Docker, pas de port)
├── scripts/                 # vérification des tags de release
├── .github/workflows/       # tests (PR, main) et release (publiée seulement si les tests passent)
├── Dockerfile, Dockerfile.e2e
├── docker-compose.yml       # application + updater
├── docker-compose.socket-proxy.yml  # option : socket Docker médiatisé
└── VERSION, CHANGELOG.md, LICENSE, README.md, pyproject.toml, requirements.txt
```

## License

MIT — See [LICENSE](LICENSE) for details.

## Pilotage réel par machine

Une machine armée (`simulation_disabled = true`, posée avec le mot `PILOTER`)
exécute ses actions en réel, **même si la simulation globale est ON**. Une
machine non armée reste simulée quel que soit le global. Le global ON est la
valeur par défaut des machines non armées ; le passer à OFF n'arme aucune
machine. La décision passe par une seule fonction, `pilotage.simulated_for(db,
machine)`. Les ASIC ne sont jamais pilotés.

