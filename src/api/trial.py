"""Local, explicit memory trials. No model calls or tool replays in a switch."""
import asyncio
from contextlib import contextmanager, ExitStack
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from src.api.agent import same_origin
from src.api.memory import _memory_registry, _session_for, get_or_create_manager_for_session
from src.memory.engine import StaleEngine
from src.memory.recovery import RecoveryError
from src.memory.v3.api_guard import HEADER, pause_memory_api, require_current, version_key
from src.utils.paths import get_project_root

router=APIRouter(prefix="/memory/{profile_id}/v3",tags=["memory"])


def modules():
    from src.memory.v3 import snapshot, importer, return_path
    return snapshot, importer, return_path


def _vault(state, create):
    if hasattr(state,"memory_snapshot_key"):
        return
    root=Path(get_project_root())/"data"/"memory-recovery"
    secret=root/"recovery.key"
    if root.is_symlink() or secret.is_symlink():
        raise RecoveryError("Invalid recovery storage")
    if not root.exists() and create:
        root.mkdir(parents=True,mode=0o700)
        with secret.open("xb") as f:
            f.write(secrets.token_bytes(32))
            f.flush()
            os.fsync(f.fileno())
    if not root.exists():
        return
    key=secret.read_bytes()
    if len(key)!=32:
        raise RecoveryError("Missing recovery secret")
    state.memory_snapshot_root=root
    state.memory_snapshot_key=key


def _quiet(app, session):
    state=app.state
    if any(k[0]==session.profile_id and not t.done()
           for k,t in getattr(state,"memory_v3_tasks",{}).items()):
        raise StaleEngine()
    db=session.conversation_store._conn
    if db.in_transaction or (db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_attempts'").fetchone()
            and db.execute("SELECT 1 FROM v3_attempts WHERE ended IS NULL LIMIT 1").fetchone()):
        raise StaleEngine()
    runtime=getattr(state,"agent_runtime",None)
    if runtime and (any(not r.terminal and r.profile_id == session.profile_id for r in runtime._runs.values())
                    or runtime.cleanup_pending(session.profile_id)):
        raise StaleEngine()
    # A suspended legacy extraction or group task may still hold a writer.
    for task in asyncio.all_tasks():
        if task is asyncio.current_task() or task.done():
            continue
        co=task.get_coro()
        relevant=False
        owners=set()
        while co is not None:
            code=getattr(co,"cr_code",None)
            if code and (code.co_name in {"_fire_task","_fire_portrait_burst_check","auto_extract",
                                         "run_profile_daily_memory_job","generate_day_summary"}
                    or code.co_filename.replace(chr(92),"/").endswith(("/memory/v3/diary.py",
                                                                     "/memory/v3/runner.py"))):
                relevant=True
                frame=getattr(co,"cr_frame",None)
                local=frame.f_locals if frame else {}
                for name in ("self","session","m","manager","profile_id"):
                    obj=local.get(name)
                    profile=obj if name=="profile_id" else getattr(obj,"_profile_id",None) or getattr(obj,"profile_id",None)
                    if isinstance(profile,str) and profile:
                        owners.add(profile)
            co=getattr(co,"cr_await",None)
        if relevant and (not owners or session.profile_id in owners):
            raise StaleEngine()


@contextmanager
def _frozen(app,session):
    with ExitStack() as stack:
        stack.enter_context(pause_memory_api(app, session.profile_id))
        runtime=getattr(app.state,"agent_runtime",None)
        if runtime:
            for lock in (runtime._state_lock,runtime.workspaces._lock):
                if not lock.acquire(blocking=False):
                    raise StaleEngine()
                stack.callback(lock.release)
        _quiet(app,session)
        yield


def _public_point(point):
    if not point:
        return None
    return dict(id=point["point_id"],verified=point.get("verified") is True,
                verified_at=point.get("verified_at"))


def _for_inventory(m, authoritative, estimate=False):
    return SimpleNamespace(estimate_upgrade=estimate, _global_memory_cfg=m._global_memory_cfg,
                           engine_registry=m.engine_registry,engine_version=m.engine_version,
                           _storage_root=m._storage_root,_profile_id=m._profile_id,
                           _cfg={**m._cfg,"legacy_vector_authoritative":authoritative})


def _plan(app,session,m,mode,locale,authoritative=False,estimate=False):
    snapshot, importer, returning=modules()
    v=m.engine_version
    if mode != ("rollback" if v.engine=="v3" else "migrate"):
        raise StaleEngine()
    point=snapshot.latest(app,session,m) if v.profile_instance and hasattr(app.state,"memory_snapshot_key") else None
    report=(returning.preview(app,session,m) if mode=="rollback" else
            importer.preview(app,session,_for_inventory(m,authoritative,estimate)))
    blockers=list(report.get("blockers",[]))
    if not point or not point.get("verified"):
        blockers.append("rehearsal_required")
    if report.get("ready") is False and not blockers:
        blockers.append("incomplete_inventory")
    digest=report.get("digest")
    if not digest:
        blockers.append("incomplete_inventory")
    signature=None
    if not blockers:
        key=app.state.memory_snapshot_key
        data=json.dumps([v.token(),mode,authoritative,point["point_id"],point["signature"],digest],
                        sort_keys=True).encode()
        signature=hmac.new(key,data,hashlib.sha256).hexdigest()
    en=locale=="en"
    counts={k:n for k,n in report.get("counts",{}).items() if type(n) is int}
    names={"eligible":"可参与日常召回","protected":"受保护","unattributed":"未附原话（含历史档案）",
           "removed":"已移除","inherited":"直接继承的旧版记忆","denied":"来源校验未通过",
           "legacy_notes":"旧随记","pending":"待处理","facts":"事实","sources":"来源",
           "excluded":"排除","invalidated":"已失效","commitments":"长期委托",
           "paused_commitments":"将暂停的委托","omitted":"未导入",
           "topic_direct":"可直接按主题归类","topic_pending":"缺少主题依据","vector_mismatch":"向量差异"}
    scope=[f"{k.replace('_',' ').capitalize() if en else names.get(k,k)} · {n}" for k,n in counts.items()]
    effect=("Keep chat and files. Pause managed journals and restore the previous engine." if en else
            "保留聊天和文件，暂停受托记录，切回之前的记忆引擎。") if mode=="rollback" else (
            "Keep the old store. Use V3 for future memory updates." if en else
            "保留旧库，之后由 V3 接管记忆更新。")
    view=dict(mode=mode,simulation=False,legacy_vector_authoritative=authoritative,
              restore_point=_public_point(point),scope=scope,
              consequences=[effect],warnings=report.get("warnings",[]),blockers=blockers,
              can_apply=bool(signature),signature=signature)
    if "upgrade" in report:
        upgrade = report["upgrade"]
        upgrade["review"] = hashlib.sha256(json.dumps(
            [report["inventory"], upgrade], sort_keys=True).encode()).hexdigest()
        view.update(counts=counts, upgrade=upgrade)
    return view,point,report


def _bind_legacy(app, session, registry):
    # Enrollment replaces the unbound manager. Do not lose the recovery
    # point's required sources if a loaded file disappeared in the meantime.
    cached = getattr(app.state, "memory_managers", {}).get(session.profile_id)
    if cached:
        for store in (cached.facts, cached.day_store):
            if store.file_initialized:
                os.stat(store._path)
    version = registry.ensure()
    _reset(app, session)
    return version


def _legacy_reader(app, session):
    # A recovery operation must never start a legacy embedding provider.
    # Read existing index files directly, without opening or caching a vector client.
    from src.api.memory import _profile_memory_config
    from src.memory.memory_manager import MemoryManager
    # A warm Chroma client holds the index files open for writing on Windows.
    # Release it inside the writer barrier before copying the legacy store.
    cached = getattr(app.state, "memory_managers", {}).get(session.profile_id)
    if cached:
        cached.release_legacy_vectors()
        return cached
    return MemoryManager(session.profile_id, session.storage_root,
                         _profile_memory_config(session.profile_id),
                         app.state.config.get_memory_config(), open_legacy_vectors=False)


def _reset(app,session):
    from src.core.session import expire_chat_context
    cached=app.state.memory_managers.pop(session.profile_id,None)
    if cached:
        cached.shutdown()
    expire_chat_context(app,session.profile_id)


def _switch(app,session,m,body,mode):
    authoritative=body.get("legacy_vector_authoritative",False)
    view,point,report=_plan(app,session,m,mode,"en",authoritative)
    if (not view["can_apply"] or body.get("confirm") is not True or
            not isinstance(body.get("signature"),str) or
            not hmac.compare_digest(view["signature"],body["signature"])):
        raise StaleEngine()
    snapshot, importer, returning=modules()
    version=m.engine_version
    generation=uuid4().hex
    registry=m.engine_registry
    if mode=="migrate":
        result=importer.stage(app,session,_for_inventory(m,authoritative),generation)
        if result.get("digest")!=report["digest"]:
            raise StaleEngine()
        target="v3"
    else:
        result=returning.stage(app,session,m,generation,report)
        target=result.get("engine")
        if target not in ("classic","v2"):
            raise StaleEngine()
    if result.get("ready") is not True or result.get("blockers"):
        raise StaleEngine()
    if target!="v3":
        dest=registry.root/"memory_legacy"/generation
        if dest.is_symlink() or dest.parent.is_symlink():
            raise StaleEngine()
        marker=dest/".legacy-instance"
        if marker.is_symlink() or marker.read_text(encoding="ascii")!=version.profile_instance:
            raise StaleEngine()
    with snapshot.guard(app,session,m,point):
        if target=="v3":
            baseline=returning.capture(app,session,m,generation)
            if baseline.get("blockers") or baseline.get("ready") is False:
                raise StaleEngine()
        _quiet(app,session)
        original_epoch=registry.generation_epoch(version)
        service=getattr(app.state,"memory_commitments",None)
        owner=(version.profile_id,version.profile_instance)
        paused=[]
        updated=None
        scope=None
        try:
            if target!="v3" and service:
                for task in service.active(*owner):
                    paused.append(service.transition(*owner,task["id"],"pause",task["version"]))
            updated=registry.activate(version,target,generation)
            _reset(app,session)
            manager=get_or_create_manager_for_session(app,session)
            if manager.engine_version!=updated:
                raise StaleEngine()
            if target == "v3" and body.get("review"):
                from src.memory.v3.vectors import upgrade_scope
                scope = upgrade_scope(manager)
        except Exception:
            if updated:
                registry.activate(updated,version.engine,version.generation,restoring_epoch=original_epoch)
                _reset(app,session)
            for task in paused:
                service.transition(*owner,task["id"],"resume",task["version"])
            raise
    receipt = dict(ok=True,switched=True,simulation=False,warnings=result.get("warnings",[]))
    if scope:
        receipt["upgrade_scope"] = scope
    return receipt


@router.post("/recovery-points/{action}")
@router.post("/migration/{action}")
async def transition(profile_id:str,action:str,body:dict,request:Request,response:Response):
    same_origin(request)
    if request.headers.get("sec-fetch-site") in {"cross-site","same-site"}:
        raise HTTPException(403,"Local access only")
    keys=request.headers.getlist(HEADER)
    if len(request.headers.getlist("origin")) > 1:
        raise HTTPException(403,"Local access only")
    if len(keys)!=1:
        raise HTTPException(409,"Refresh memory")
    key=keys[0]
    app=request.app
    session=_session_for(app,profile_id)
    if not session or session.profile_id!=profile_id:
        raise HTTPException(404,"Profile not loaded")
    migration="/migration/" in request.scope["route"].path
    if action not in ({"preview","apply","rollback","upgrade"} if migration else {"create","verify","backup"}):
        raise HTTPException(404,"Unknown action")
    uid=body.get("request_id")
    authoritative=body.get("legacy_vector_authoritative",False)
    if type(authoritative) is not bool or (authoritative and action not in ("preview","apply","upgrade")):
        raise HTTPException(422,"Invalid migration option")
    if action!="preview" and (not isinstance(uid,str) or not 1<=len(uid)<=128):
        raise HTTPException(422,"Operation ID required")
    try:
        with _frozen(app,session):
            registry=_memory_registry(request,profile_id)
            version=require_current(registry,key)
            _vault(app.state,action=="create")
            if not hasattr(app.state,"memory_trial_receipts"):
                app.state.memory_trial_receipts={}
            cache=app.state.memory_trial_receipts
            receipt=(key,uid)
            if action!="preview" and receipt in cache:
                raise StaleEngine()
            if action=="create" and not version.profile_instance:
                version=_bind_legacy(app,session,registry)
            if action in ("preview","upgrade") and version.engine!="v3":
                from src.api.memory import _profile_memory_config
                from src.config.memory_v3 import resolve_settings
                global_cfg = app.state.config.get_memory_config()
                local = _profile_memory_config(profile_id)
                cfg = {**global_cfg, **{k:v for k,v in local.items() if v is not None}}
                cfg.update(resolve_settings(getattr(app.state.config, "memory", global_cfg), {"memory_config":local}))
                cfg["embedding"] = dict(global_cfg.get("embedding") or {})
                m=SimpleNamespace(engine_version=version,engine_registry=registry,
                    _profile_id=profile_id,_storage_root=str(registry.root),
                    _global_memory_cfg=global_cfg, _cfg=cfg)
            elif version.engine != "v3" and (action != "backup" or profile_id not in getattr(app.state, "memory_managers", {})):
                m = _legacy_reader(app, session)
            else:
                m=get_or_create_manager_for_session(app,session)
            if m.engine_version!=version:
                raise StaleEngine()
            snapshot,_,_=modules()
            if action=="preview":
                data,_,_=_plan(app,session,m,body.get("mode"),body.get("locale"),authoritative,estimate=True)
            elif action=="upgrade":
                view,_,report = _plan(app,session,m,"migrate","en",authoritative,estimate=True)
                if (body.get("confirm") is not True or not body.get("review")
                        or body["review"] != view.get("upgrade",{}).get("review")
                        or set(view["blockers"]) - {"unbound_profile", "rehearsal_required"}):
                    raise StaleEngine()
                _vault(app.state,True)
                if not version.profile_instance:
                    version=_bind_legacy(app,session,registry)
                m = _legacy_reader(app, session)
                if m.engine_version != version:
                    raise StaleEngine()
                point=snapshot.create(app,session,m)
                verified=snapshot.rehearse(app,session,m,point)
                checked,latest,fresh=_plan(app,session,m,"migrate","en",authoritative)
                if (not verified.get("verified") or not checked["can_apply"]
                        or latest["point_id"] != point["point_id"]
                        or fresh["inventory"] != report["inventory"]):
                    raise StaleEngine()
                data=_switch(app,session,m,dict(body,signature=checked["signature"]),"migrate")
                data["restore_point"]=_public_point(verified)
            elif action in {"create","verify"}:
                if action=="create":
                    point=snapshot.create(app,session,m)
                else:
                    point=snapshot.latest(app,session,m)
                    if not point or body.get("point_id")!=point["point_id"]:
                        raise StaleEngine()
                    point=snapshot.rehearse(app,session,m,point)
                data=dict(restore_point=_public_point(point),warnings=[])
            elif action=="backup":
                from src.api.sessions import backup_session_memory
                raw=await backup_session_memory(session.id,request)
                data=dict(ok=raw["ok"],files=raw["files"],
                          warnings=["incomplete_backup"] if raw["warnings"] else [])
            else:
                data=_switch(app,session,m,body,"migrate" if action=="apply" else "rollback")
            current=registry.inspect()
            if version_key(current)!=key:
                data.update(switched=True,version=current.token(),version_key=version_key(current))
            if action!="preview":
                if len(cache)>=512:
                    cache.pop(next(iter(cache)))
                cache[receipt]=True
            response.headers[HEADER]=key
            response.headers["Cache-Control"]="no-store"
            return data
    except (StaleEngine,RecoveryError,PermissionError,ValueError,sqlite3.Error,OSError) as exc:
        # Snapshot verification wraps filesystem errors. Do not expose the file path.
        if getattr(exc.__cause__ or exc, "winerror", None) in (32, 33):
            raise HTTPException(423, "Memory file in use") from None
        raise HTTPException(409,"Refresh memory and verify the recovery point") from None
