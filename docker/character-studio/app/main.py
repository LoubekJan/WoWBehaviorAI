"""LAN authoring with durable drafts and explicit, saved-revision deployments."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import zipfile
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from .catalog import CatalogStore
from .deployment import DeploymentError, DeploymentQueue, read_json, snapshot_sha, utc_now
from .models import (Appearance, Authoring, Card, DraftInput, DraftUpdate, FullGenerationInput, GeneratedCardProposal,
                     GenerationInput, GenerationModelChoice, TargetIdentity, default_appearance,
                     import_profile, native_profile, native_template, plain, strict_json, validate_appearance)
from .storage import DraftStore, StoreError
from .targets import TargetRegistry

APP_DIR = Path(__file__).parent
# Windows may associate .js with text/plain in its registry. ES modules must
# retain their JavaScript media type when this app is previewed on that host.
mimetypes.add_type("text/javascript", ".js")
MAX_REQUEST_BYTES = 65536
MAX_GENERATION_BYTES = 32768
MAX_FULL_GENERATION_BYTES = 65536
MAX_FULL_CONTEXT_BYTES = 128 * 1024
MAX_MODEL_LIST_BYTES = 65536
COOKIE_NAME = "character_studio_session"


def create_app(*, data_dir: Path | None = None, catalog_path: Path | None = None,
               source_dir: Path | None = None, appearance_dir: Path | None = None,
               model_data_dir: Path | None = None, ai_url: str | None = None,
               ai_transport: httpx.AsyncBaseTransport | None = None, password: str | None = None,
               project_root: Path | None = None, population_profile: str | None = None,
               target_registry: TargetRegistry | None = None,
               deployment_request_dir: Path | None = None, deployment_status_dir: Path | None = None,
               deployment_enabled: bool | None = None, overrides_dir: Path | None = None,
               npc_agents_enabled: bool | None = None) -> FastAPI:
    app = FastAPI(title="AI World Character Studio", version="1.0.0")
    # Compose explicitly supplies /data. A host-side import/test must not try
    # to create a privileged filesystem-root directory on Linux CI runners.
    development_root = APP_DIR.parents[2] if len(APP_DIR.parents) > 2 else Path.cwd()
    development_data = str(development_root / "runtime" / "character-studio")
    app.state.store = DraftStore(data_dir or Path(os.getenv("CHARACTER_STUDIO_DATA_DIR", development_data)))
    app.state.catalog_path = catalog_path or Path(os.getenv("CHARACTER_STUDIO_CATALOG", "/catalog/catalog.json"))
    app.state.catalog_store = CatalogStore(app.state.catalog_path)
    app.state.source_dir = source_dir or Path(os.getenv("CHARACTER_STUDIO_SOURCE_DIR", "/source-profiles"))
    app.state.appearance_dir = appearance_dir or Path(os.getenv("CHARACTER_STUDIO_APPEARANCE_DIR", "/source-appearances"))
    app.state.ai_url = ai_url if ai_url is not None else os.getenv("CHARACTER_STUDIO_AI_URL", "http://ai-server:8000")
    app.state.ai_transport = ai_transport
    app.state.password = password if password is not None else os.getenv("CHARACTER_STUDIO_PASSWORD", "")
    app.state.project_root = project_root or Path(os.getenv("CHARACTER_STUDIO_PROJECT_DIR", str(development_root)))
    app.state.population_profile = population_profile if population_profile is not None else os.getenv("LAB_AI_PROFILE", "")
    # Report configured control only. Previewing a saved card must not issue an
    # inference request or claim that the model is healthy.
    app.state.npc_agents_enabled = npc_agents_enabled if npc_agents_enabled is not None else os.getenv("LAB_NPC_AGENTS_ENABLED", "0") == "1"
    app.state.target_registry = target_registry
    app.state.csrf_secret = secrets.token_bytes(32)
    app.state.overrides_dir = overrides_dir or (Path(os.environ['CHARACTER_STUDIO_OVERRIDES_DIR'])
                                               if os.getenv('CHARACTER_STUDIO_OVERRIDES_DIR') else None)
    app.state.deployments = DeploymentQueue(
        deployment_request_dir or Path(os.getenv('CHARACTER_STUDIO_DEPLOY_REQUESTS_DIR', '/deploy-requests')),
        deployment_status_dir or Path(os.getenv('CHARACTER_STUDIO_DEPLOY_STATUS_DIR', '/deploy-status')),
        app.state.csrf_secret, deployment_enabled if deployment_enabled is not None
        else os.getenv('CHARACTER_STUDIO_DEPLOY_ENABLED', '0') == '1')
    app.state.model_data_dir = model_data_dir or Path(os.getenv("CHARACTER_STUDIO_MODEL_DATA_DIR", "/model-data"))
    app.mount("/static", StaticFiles(directory=APP_DIR / "static", check_dir=False), name="static")
    if app.state.model_data_dir.is_dir():
        app.mount("/model-data", StaticFiles(directory=app.state.model_data_dir), name="model-data")

    def token_for(nonce: str):
        return hmac.new(app.state.csrf_secret, nonce.encode("ascii"), hashlib.sha256).hexdigest()

    def targets():
        # Revalidate operator metadata on every export/catalog request. A bind
        # mount changing during a deployment must not authorize stale targets.
        return app.state.target_registry or TargetRegistry.load(app.state.project_root, app.state.population_profile)

    def catalog_snapshot():
        try:
            return app.state.catalog_store.load()
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError, RecursionError):
            raise HTTPException(503, "Ověřený katalog vzhledů není dostupný.") from None

    def load_catalog():
        return catalog_snapshot().data

    def check_appearance(appearance):
        snapshot = catalog_snapshot()
        validate_appearance(appearance, snapshot.data, equipment_keys=snapshot.equipment_keys)

    def check_draft(draft):
        try:
            check_appearance(draft.appearance)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        if request.url.path != "/health" and app.state.password:
            supplied = request.headers.get("authorization", "")
            valid = False
            if supplied.startswith("Basic "):
                try:
                    username, separator, secret = base64.b64decode(supplied[6:], validate=True).decode("utf-8").partition(":")
                    valid = bool(separator) and secrets.compare_digest(username.encode("utf-8"), b"studio") and secrets.compare_digest(secret.encode("utf-8"), app.state.password.encode("utf-8"))
                except (ValueError, UnicodeError):
                    pass
            if not valid:
                return JSONResponse({"detail": "Přihlaste se do editoru účtem studio."}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="Character Studio", charset="UTF-8"'})
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            expected = str(request.base_url).rstrip("/")
            nonce = request.cookies.get(COOKIE_NAME, "")
            token = request.headers.get("x-csrf-token", "")
            if (origin is not None and origin != expected
                    or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
                    or not re.fullmatch(r"[a-f0-9]{64}", nonce)
                    or not secrets.compare_digest(token_for(nonce), token)):
                return JSONResponse({"detail": "Relace editoru vypršela. Obnovte stránku a zkuste to znovu."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(StoreError)
    async def store_error(_request, exc: StoreError):
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    @app.exception_handler(DeploymentError)
    async def deployment_error(_request, exc: DeploymentError):
        return JSONResponse({'detail': exc.message}, status_code=exc.status)

    async def payload(request: Request, model=None):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Požadavek musí obsahovat application/json.")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "Požadavek přesahuje 64 KiB.")
        try:
            decoded = strict_json(bytes(body))
            return model.model_validate(decoded) if model is not None else decoded
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(422, "Neplatná data postavy. Zkontrolujte povinná pole, textové limity a celočíselná ID.") from None

    def identity(value: str):
        if not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", value):
            raise HTTPException(404, "Postava nebyla nalezena.")
        return value

    def exports(value: str):
        doc = app.state.store.get(identity(value))
        try:
            card = Card.model_validate(doc["card"])
            appearance = Appearance.model_validate(doc["appearance"])
            check_appearance(appearance)
            profile = native_profile(card)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        binding = targets().validate(card.agent_id, card.spawn_id, card.map_id)
        if not binding["eligible"]:
            raise HTTPException(422 if binding["registry_available"] else 503, binding["reason"])
        sidecar = {"schema_version": 1, "spawn_id": profile["spawn_id"], "map_id": profile["map_id"],
                   "appearance": appearance.model_dump()}
        return doc, profile, sidecar

    def attachment(value, filename):
        body = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        return Response(body, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    def template_export_value(doc):
        # Resolve metadata again at the export boundary, not from the draft or
        # client-supplied entry fields. The native installer clones all game
        # columns/resources from this reviewed base, changing its private name.
        registry = targets()
        card = Card.model_validate(doc["card"])
        binding = registry.validate(card.agent_id, card.spawn_id, card.map_id)
        if not binding["eligible"]:
            raise HTTPException(422 if binding["registry_available"] else 503, binding["reason"])
        try:
            return native_template(card, Authoring.model_validate(doc["authoring"]), binding["target"], registry.profile)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def index():
        path = APP_DIR / "static" / "index.html"
        if not path.is_file():
            raise HTTPException(503, "Rozhraní editoru není dostupné.")
        return FileResponse(path)

    @app.get("/api/session")
    def session(request: Request, response: Response):
        nonce = request.cookies.get(COOKIE_NAME, "")
        if not re.fullmatch(r"[a-f0-9]{64}", nonce):
            nonce = secrets.token_hex(32)
        response.set_cookie(COOKIE_NAME, nonce, httponly=True, samesite="strict", secure=request.url.scheme == "https", max_age=43200)
        return {"csrf_token": token_for(nonce)}

    @app.get("/api/catalog")
    async def catalog():
        snapshot = catalog_snapshot()
        result = snapshot.data
        seeds_by_id = {}
        try:
            paths = sorted(app.state.source_dir.glob("*.json"))[:128]
            if app.state.overrides_dir is not None:
                paths += sorted((app.state.overrides_dir / 'npc_agents').glob('*.json'))[:128]
        except OSError:
            paths = []
        for path in paths:
            try:
                if path.is_symlink() or path.stat().st_size > 16384:
                    continue
                card = import_profile(strict_json(path.read_bytes()))
                appearance = default_appearance(result, gender=1 if card.spawn_id == "901036" else 0)
                origin = "default"
                sidepaths = [app.state.appearance_dir / f"{card.spawn_id}.json"]
                if app.state.overrides_dir is not None:
                    sidepaths.insert(0, app.state.overrides_dir / 'npc_appearances' / f'{card.spawn_id}.json')
                for sidepath in sidepaths:
                    try:
                        if sidepath.is_file() and not sidepath.is_symlink() and sidepath.stat().st_size <= 8192:
                            sidecar = strict_json(sidepath.read_bytes())
                            if (isinstance(sidecar, dict) and set(sidecar) == {"schema_version", "spawn_id", "map_id", "appearance"}
                                    and type(sidecar["schema_version"]) is int and sidecar["schema_version"] == 1
                                    and type(sidecar["spawn_id"]) is int and sidecar["spawn_id"] == int(card.spawn_id)
                                    and type(sidecar["map_id"]) is int and sidecar["map_id"] == card.map_id):
                                candidate = Appearance.model_validate(sidecar["appearance"])
                                validate_appearance(candidate, result, equipment_keys=snapshot.equipment_keys)
                                appearance = candidate
                                origin = "source"
                                break
                    except (OSError, ValueError, UnicodeError, RecursionError):
                        continue
                seeds_by_id[card.spawn_id] = {"key": card.spawn_id, "card": card.model_dump(), "appearance": appearance.model_dump(), "appearance_source": origin}
            except (OSError, ValueError, UnicodeError, RecursionError):
                continue
        seeds = list(seeds_by_id.values())
        available = False
        if app.state.ai_url:
            try:
                async with httpx.AsyncClient(timeout=2, transport=app.state.ai_transport) as client:
                    response = await client.get(app.state.ai_url.rstrip("/") + "/health")
                    health = response.json()
                    if isinstance(health, dict):
                        authoring_health = "character_studio_model_enabled" in health or "character_studio_model_configured" in health
                        enabled_key, configured_key = ("character_studio_model_enabled", "character_studio_model_configured") if authoring_health else ("npc_model_enabled", "npc_model_configured")
                        available = response.status_code == 200 and health.get(enabled_key) is True and health.get(configured_key) is True
            except (httpx.HTTPError, ValueError):
                pass
        registry = targets()
        names = {(seed["card"]["spawn_id"], seed["card"]["map_id"]): seed["card"]["name"] for seed in seeds}
        target_rows = [target.public() for target in registry.targets]
        for target in target_rows:
            if (target["spawn_id"], target["map_id"]) in names:
                target["name"] = names[(target["spawn_id"], target["map_id"])]
        return {**result, "source_profiles": seeds, "targets": target_rows, "target_registry": registry.metadata(),
                "limits": {"name_characters": 32, "name_utf8_bytes": 80,
                "backstory_utf8_bytes": 8192, "personality_utf8_bytes": 2048, "native_profile_bytes": 16384, "max_characters": DraftStore.MAX_DRAFTS},
                "model": {"available": available},
                "appearance_supported": registry.profile not in ('residents-v10', 'residents-v11', 'living-v11'),
                "preview": {"available": (app.state.model_data_dir / "manifest.json").is_file()}}

    @app.post("/api/validate-target")
    async def validate_target(request: Request):
        identity = await payload(request, TargetIdentity)
        return targets().validate(identity.agent_id, identity.spawn_id, identity.map_id)

    @app.get("/api/characters")
    def characters():
        return {"characters": app.state.store.list()}

    @app.get("/api/characters/{character_id}")
    def character(character_id: str):
        return app.state.store.get(identity(character_id))

    @app.post("/api/characters", status_code=201)
    async def create_character(request: Request):
        draft = await payload(request, DraftInput)
        check_draft(draft)
        return app.state.store.create(draft)

    @app.put("/api/characters/{character_id}")
    async def update_character(character_id: str, request: Request):
        identity(character_id)
        draft = await payload(request, DraftUpdate)
        check_draft(draft)
        return app.state.store.update(character_id, draft.revision, DraftInput.model_validate(draft.model_dump(exclude={"revision"})))

    @app.delete("/api/characters/{character_id}")
    def delete_character(character_id: str, revision: int = Query(ge=1, le=2**31 - 1)):
        app.state.store.delete(identity(character_id), revision)
        return {"deleted": True, "id": character_id}

    @app.post("/api/import-profile", status_code=201)
    async def import_native_profile(request: Request):
        raw = await payload(request)
        try:
            card = import_profile(raw)
            appearance = default_appearance(load_catalog(), gender=1 if card.spawn_id == "901036" else 0)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return app.state.store.create(DraftInput(card=card, appearance=appearance))

    @app.post("/api/import-draft", status_code=201)
    async def import_draft(request: Request):
        raw = await payload(request)
        keys = {"id", "revision", "created_at", "updated_at", "card", "appearance", "authoring", "schema_version"}
        if (not isinstance(raw, dict) or not set(raw).issubset(keys)
                or not {"card", "appearance"}.issubset(raw) or raw.get("schema_version", 1) != 1):
            raise HTTPException(422, "Soubor není podporovaný export charakterového draftu.")
        try:
            value = DraftInput.model_validate({key: raw[key] for key in ("card", "appearance", "authoring") if key in raw})
        except ValueError:
            raise HTTPException(422, "Draft obsahuje neplatné hodnoty.") from None
        check_draft(value)
        # Imported storage IDs/revisions are never trusted as update authority.
        return app.state.store.create(value)

    @app.get("/api/characters/{character_id}/draft")
    def draft_export(character_id: str):
        doc = app.state.store.get(identity(character_id))
        return attachment({"schema_version": 1, **doc}, f"character-{doc['id']}.json")

    @app.get("/api/characters/{character_id}/profile")
    def profile_export(character_id: str):
        _doc, profile, _appearance = exports(character_id)
        return attachment(profile, f"{profile['spawn_id']}.json")

    @app.get("/api/characters/{character_id}/appearance")
    def appearance_export(character_id: str):
        _doc, profile, appearance = exports(character_id)
        if targets().profile in ("residents-v10", "residents-v11", "living-v11"):
            raise HTTPException(422, "Obyvatelé používají původní herní vzhled. Návrh vzhledu lze uložit v draftu; tento profil jej do hry nenasazuje.")
        return attachment(appearance, f"{profile['spawn_id']}.json")

    @app.get("/api/characters/{character_id}/template")
    def template_export(character_id: str):
        doc, profile, _appearance = exports(character_id)
        return attachment(template_export_value(doc), f"{profile['spawn_id']}.json")

    @app.get("/api/characters/{character_id}/bundle")
    @app.get("/api/characters/{character_id}/bundle.zip")
    def bundle_export(character_id: str):
        doc, profile, appearance = exports(character_id)
        population_profile = targets().profile
        resident = population_profile in ("residents-v10", "residents-v11", "living-v11")
        template = template_export_value(doc) if population_profile in ("full-v8", "residents-v10", "residents-v11", "living-v11", "living-v12") else None
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            runtime_files = (("npc_agents", profile),) if resident else (("npc_agents", profile), ("npc_appearances", appearance))
            for folder, item in runtime_files:
                bundle.writestr(f"{folder}/{profile['spawn_id']}.json", json.dumps(item, ensure_ascii=False, indent=2) + "\n")
            if template:
                bundle.writestr(f"npc_templates/{profile['spawn_id']}.json", json.dumps(template, ensure_ascii=False, indent=2) + "\n")
            bundle.writestr("character-studio-draft.json", json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
            bundle.writestr("README.txt", "CHARACTER STUDIO — export pro WoW 3.3.5a\n\n"
                "npc_agents/ obsahuje přesnou šestipolovou charakterovou kartu.\n"
                + (("Obyvatelé používají původní herní vzhled a řízení AI World. LLM řízení se zapíná samostatně.\n" if population_profile in ("living-v11", "living-v12") else
                    "Obyvatelé používají původní herní vzhled a běžné herní AI. LLM řízení zůstává vypnuté.\n")
                   + "Vzhled uložený v draftu je návrh pro další úpravy. Do hry se tímto balíčkem neinstaluje.\n"
                   if resident else "npc_appearances/ obsahuje samostatný vzhled stejného spawnu.\n")
                + ("npc_templates/ obsahuje předpis samostatné herní šablony se jménem a podtitulem.\n"
                   "Řízené offline nasazení vytvoří úplnou kopii parametrů a souvisejících zdrojů původní šablony.\n"
                   "Změna této postavy nepřejmenuje ostatní NPC se stejným původním modelem.\n"
                   if template else "Tento starší profil exportuje jen kartu a vzhled; balíček NEOBSAHUJE vlastní herní šablonu ani změnu jména nad NPC.\n") +
                "Tyto soubory patří do odpovídajících data/ adresářů projektu.\n"
                "Před použitím ověřte skutečné spawn ID, mapu a registraci spravovaného NPC.\n"
                "Profil sám NPC nespawnuje ani nezapíná jeho řízení.\n"
                "Při nasazení zachovejte všechny adresáře obsažené v balíčku. Šablony se instalují offline před spuštěním worldserveru.\n"
                "Worldserver načítá profily a vzhled při spuštění; změna vyžaduje řízené nasazení a restart.\n"
                "Editor nic automaticky nemění v běžícím světě. Uchovejte charakterový draft pro další úpravy.\n")
        return Response(archive.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="character-{profile["spawn_id"]}.zip"'})

    def deployment_snapshot(character_id, revision):
        if type(revision) is not int or not 1 <= revision < 2**63:
            raise DeploymentError(422, 'Chybí platná uložená revize postavy.')
        doc, profile, appearance = exports(character_id)
        if doc['revision'] != revision:
            raise DeploymentError(409, 'Postava se změnila. Načtěte uloženou verzi a otevřete nový náhled nasazení.')
        registry = targets()
        if registry.profile != 'living-v12':
            raise DeploymentError(422, 'Přímé nasazování podporuje aktivní svět living-v12.')
        template = template_export_value(doc)
        digest = snapshot_sha(profile, doc['authoring'], appearance['appearance'])
        return doc, profile, appearance, template, digest

    @app.get('/api/deployment')
    def deployment_capabilities():
        return app.state.deployments.capabilities(targets().profile)

    @app.get('/api/characters/{character_id}/deployment')
    def character_deployment(character_id: str):
        app.state.store.get(identity(character_id))
        return {**app.state.deployments.capabilities(targets().profile),
                'latest': app.state.deployments.latest(character_id)}

    @app.get('/api/deployments/{job_id}')
    def deployment_status(job_id: str):
        return app.state.deployments.get(job_id)

    @app.post('/api/characters/{character_id}/deployment-preview')
    async def deployment_preview(character_id: str, request: Request):
        raw = await payload(request)
        if not isinstance(raw, dict) or set(raw) != {'revision'}:
            raise DeploymentError(422, 'Náhled vyžaduje právě uloženou revizi postavy.')
        app.state.deployments.require_available(targets().profile)
        doc, profile, sidecar, template, digest = deployment_snapshot(character_id, raw['revision'])
        proof, confirmation = app.state.deployments.confirmation(character_id, doc['revision'], digest, targets().profile)
        replaces_name = ''
        roots = ([app.state.overrides_dir / 'npc_agents'] if app.state.overrides_dir is not None else []) + [app.state.source_dir]
        for root in roots:
            try:
                candidate = import_profile(read_json(root / f'{profile["spawn_id"]}.json', 16384))
                if (candidate.spawn_id, candidate.map_id) == (str(profile['spawn_id']), profile['map_id']):
                    replaces_name = candidate.name
                    break
            except (OSError, ValueError, UnicodeError, RecursionError):
                continue
        return {'id': proof['id'], 'character_id': character_id, 'revision': doc['revision'],
                'draft_sha256': digest, 'confirmation': confirmation, 'profile': targets().profile,
                'spawn_id': str(profile['spawn_id']), 'map_id': profile['map_id'], 'name': profile['name'],
                'title': template['title'], 'appearance': sidecar['appearance'], 'replaces_name': replaces_name,
                'requires_restart': True, 'llm_enabled': app.state.npc_agents_enabled,
                'expires_at': datetime.fromtimestamp(proof['expires'], timezone.utc).isoformat()}

    @app.post('/api/characters/{character_id}/deploy', status_code=202)
    async def deploy_character(character_id: str, request: Request):
        raw = await payload(request)
        if (not isinstance(raw, dict) or set(raw) != {'id', 'revision', 'draft_sha256', 'confirmation'}
                or not all(isinstance(raw[key], str) for key in ('id', 'draft_sha256', 'confirmation'))):
            raise DeploymentError(422, 'Nasazení vyžaduje nezměněný potvrzený náhled.')
        doc, profile, sidecar, _template, digest = deployment_snapshot(character_id, raw['revision'])
        registry = targets()
        app.state.deployments.verify_confirmation(raw['confirmation'], character_id, doc['revision'],
                                                 digest, registry.profile, raw['id'])
        if raw['draft_sha256'] != digest:
            raise DeploymentError(409, 'Obsah postavy se změnil. Otevřete nový náhled nasazení.')
        latest = app.state.deployments.latest(character_id)
        if latest and latest['state'] in ('queued', 'validating', 'stopping', 'installing', 'starting') and latest['id'] != raw['id']:
            raise DeploymentError(409, 'Pro tuto postavu již probíhá nasazení. Počkejte na jeho dokončení.')
        manifest = {'schema_version': 1, 'id': raw['id'], 'character_id': character_id,
                    'revision': doc['revision'], 'profile': registry.profile, 'created_at': utc_now(),
                    'card': profile, 'authoring': doc['authoring'], 'appearance': sidecar['appearance'],
                    'draft_sha256': digest}
        # The web process can only enqueue this bounded snapshot. The host
        # worker independently revalidates it before any Docker/SQL operation.
        return app.state.deployments.enqueue(manifest)

    @app.get("/api/generation-models")
    async def generation_models():
        unavailable = {"available": False, "default_model": "", "models": [],
                       "reason": "Seznam modelů není dostupný. Zkuste jej znovu načíst."}
        if not app.state.ai_url:
            return unavailable
        body = bytearray()
        try:
            async with httpx.AsyncClient(timeout=12, transport=app.state.ai_transport) as client:
                async with client.stream("GET", app.state.ai_url.rstrip("/") + "/character-studio/models") as response:
                    if response.status_code != 200:
                        return unavailable
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_MODEL_LIST_BYTES:
                            return unavailable
            result = strict_json(bytes(body))
            if (not isinstance(result, dict) or set(result) != {"available", "default_model", "models", "reason"}
                    or type(result["available"]) is not bool or not isinstance(result["models"], list)
                    or len(result["models"]) > 256 or not isinstance(result["default_model"], str)):
                return unavailable
            choices = [GenerationModelChoice.model_validate(row).model_dump() for row in result["models"]]
            identities = {row["id"] for row in choices}
            if (len(identities) != len(choices) or not result["available"] or not choices
                    or result["default_model"] and result["default_model"] not in identities):
                return unavailable
            return {"available": True, "default_model": result["default_model"], "models": choices, "reason": ""}
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError):
            # Never expose a backend address, key or arbitrary upstream error.
            return unavailable

    @app.post("/api/validate-generated-card")
    async def validate_generated_card(request: Request):
        proposal = await payload(request, GeneratedCardProposal)
        try:
            check_appearance(proposal.appearance)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return proposal.model_dump()

    @app.post("/api/generate-card")
    async def generate_card(request: Request):
        draft = await payload(request, FullGenerationInput)
        check_draft(draft)
        if not app.state.ai_url:
            raise HTTPException(503, "Generátor postav není nakonfigurovaný.")
        # Import lazily so existing draft/export paths do not depend on model
        # inference. This module grounds all choices in the reviewed catalog.
        from .generation import prepare_generation, resolve_generation
        snapshot = catalog_snapshot()
        try:
            model_payload, grounding = prepare_generation(draft, snapshot.data)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if len(json.dumps(model_payload, ensure_ascii=False).encode("utf-8")) > MAX_FULL_CONTEXT_BYTES:
            raise HTTPException(422, "Podklady pro celou kartu přesahují 128 KiB. Zkraťte autorské poznámky.")
        body = bytearray()
        try:
            async with httpx.AsyncClient(timeout=310, transport=app.state.ai_transport) as client:
                async with client.stream("POST", app.state.ai_url.rstrip("/") + "/character-studio/generate-card", json=model_payload) as response:
                    messages = {422: "Vybraný model nebo podklady návrhu nejsou platné.",
                                429: "Model právě zpracovává jiný návrh. Zkuste to za chvíli.",
                                503: "Generátor nebo vybraný model není dostupný.",
                                504: "Model nestihl vytvořit celou kartu v časovém limitu."}
                    if response.status_code in messages:
                        raise HTTPException(response.status_code, messages[response.status_code])
                    if response.status_code != 200:
                        raise HTTPException(502, "Model nevrátil platný návrh celé karty. Uložená postava zůstává beze změny.")
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_FULL_GENERATION_BYTES:
                            raise HTTPException(502, "Návrh celé karty je příliš velký.")
            proposal = resolve_generation(strict_json(bytes(body)), grounding, draft)
            validated = GeneratedCardProposal.model_validate(proposal)
            check_appearance(validated.appearance)
            return validated.model_dump()
        except httpx.TimeoutException:
            raise HTTPException(504, "Model nestihl vytvořit celou kartu v časovém limitu.") from None
        except httpx.HTTPError:
            raise HTTPException(503, "Spojení s generátorem postav není dostupné.") from None
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(502, "Model nevrátil platný návrh celé karty. Uložená postava zůstává beze změny.") from None

    @app.post("/api/generate")
    async def generate(request: Request):
        draft = await payload(request, GenerationInput)
        check_draft(draft)
        if not draft.card.name.strip():
            raise HTTPException(422, "Před generováním vyplňte jméno postavy.")
        if not app.state.ai_url:
            raise HTTPException(503, "Pomocník pro psaní není nakonfigurovaný.")
        model_payload = {"profile": draft.card.model_dump(include={"name", "backstory", "personality"}),
                         "appearance": {**draft.appearance.model_dump(), "equipment": []}, "authoring": draft.authoring.model_dump(),
                         "instruction": draft.instruction}
        if len(json.dumps(model_payload, ensure_ascii=False).encode("utf-8")) > 32768:
            raise HTTPException(422, "Podklady pro model přesahují 32 KiB. Zkraťte autorské poznámky.")
        body = bytearray()
        try:
            async with httpx.AsyncClient(timeout=35, transport=app.state.ai_transport) as client:
                async with client.stream("POST", app.state.ai_url.rstrip("/") + "/character-studio/generate", json=model_payload) as response:
                    if response.status_code not in (200, 429, 503, 504):
                        raise HTTPException(502, "Model nevrátil platný návrh. Uložená postava zůstává beze změny.")
                    if response.status_code != 200:
                        messages = {429: "Model právě zpracovává jiný návrh. Zkuste to za chvíli.",
                                    503: "Model není zapnutý nebo nakonfigurovaný.", 504: "Model nestihl odpovědět v časovém limitu."}
                        raise HTTPException(response.status_code, messages[response.status_code])
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_GENERATION_BYTES:
                            raise HTTPException(502, "Odpověď modelu je příliš velká.")
            proposal = strict_json(bytes(body))
            if not isinstance(proposal, dict) or set(proposal) != {"backstory", "personality", "suggestions"}:
                raise ValueError("proposal shape")
            candidate = draft.card.model_copy(update={"backstory": proposal["backstory"], "personality": proposal["personality"]})
            Card.model_validate(candidate.model_dump())
            if not candidate.backstory.strip() or not candidate.personality.strip():
                raise ValueError("empty proposal")
            if (not isinstance(proposal["suggestions"], list) or len(proposal["suggestions"]) > 4
                    or any(not isinstance(s, str) for s in proposal["suggestions"])):
                raise ValueError("suggestions")
            for suggestion in proposal["suggestions"]:
                plain(suggestion, 512, lines=False)
            return proposal
        except httpx.TimeoutException:
            raise HTTPException(504, "Model nestihl odpovědět v časovém limitu.") from None
        except httpx.HTTPError:
            raise HTTPException(503, "Spojení s pomocníkem pro psaní není dostupné.") from None
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(502, "Model nevrátil platný návrh. Uložená postava zůstává beze změny.") from None

    return app


app = create_app()
