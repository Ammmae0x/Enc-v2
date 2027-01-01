from bot.utils.file_io import file_io
import asyncio
import inspect
import signal
import sys

from bot import LOGS, pyro, queue_lock, tele
from bot.config import _bot, conf
from bot.fun.emojis import enmoji, enmoji2
from bot.fun.quips import enquip, enquip2
from bot.utils.bot_utils import cancel_background_tasks, track_background_task
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.log_utils import logger
from bot.utils.rss_utils import scheduler
from bot.utils.tg_gate import tg_gate
from bot.workers.auto.schedule import (
    init_daily_digest_on_startup,
    init_encode_window_on_startup,
    window_scheduler,
)
from bot.workers.auto.status import autostat
from bot.workers.auto.transcode import thing
from bot.workers.downloaders.dl_helpers import cancel_prefetch
from bot.workers.encoders.encode import kill_all_active_encoders

from .before import entime, version_file

_terminating = False
SHUTDOWN_SECONDS = 8.0
_shutdown_deadline = None
_shutdown_flush_failed = False
_queue_worker_task: asyncio.Task | None = None


def _find_queue_worker_tasks() -> list[asyncio.Task]:
    """Return active queue worker tasks (`something()`) to cancel immediately on shutdown."""
    tasks: list[asyncio.Task] = []
    seen: set[int] = set()
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None

    candidates: list[asyncio.Task] = []
    if _queue_worker_task is not None:
        candidates.append(_queue_worker_task)
    try:
        from bot.utils.bot_utils import _BACKGROUND_TASKS

        for t in list(_BACKGROUND_TASKS):
            if isinstance(t, asyncio.Task) and t.get_name() == "queue_worker":
                candidates.append(t)
    except Exception:
        pass

    for t in candidates:
        if t is None or t is current or t.done() or id(t) in seen:
            continue
        seen.add(id(t))
        tasks.append(t)
    return tasks


_QUEUE_HEALTH_INTERVAL = 10.0
_QUEUE_RESTART_COOLDOWN = 300.0


def _queue_worker_health_tick(state: dict, now: float) -> str:
    """Re-arm an unexpectedly stopped scheduler only at an idle, durable boundary."""
    global _queue_worker_task
    if _terminating or getattr(_bot, "shutting_down", False) or not _bot.started:
        return "inactive"
    if _find_queue_worker_tasks():
        state["missing_since"] = None
        return "healthy"

    # Require two observations; a cancelled worker may still be unwinding.
    if state.get("missing_since") is None:
        state["missing_since"] = now
        LOGS.warning("[queue_health] Queue worker missing; checking a safe recovery boundary.")
        return "observing"
    if now - state["missing_since"] < _QUEUE_HEALTH_INTERVAL:
        return "observing"
    if now < state.get("next_restart", 0.0):
        return "cooldown"

    from bot import batch_lock, config_lock
    from bot.utils.db_utils import queue_write_pending, unhydrated_queue_stores
    from bot.workers.auto import job_control
    from bot.workers.auto.pipeline import upload_pipeline

    # An explicit pause/drain or an unresolved database write is not a dead
    # queue. Never start a second worker while another stage owns media.
    if (
        getattr(_bot, "paused", ())
        or getattr(_bot, "draining", False)
        or getattr(_bot, "pause_after_current", False)
        or getattr(_bot, "abtest_active", False)
        or job_control.active is not None
        or job_control.delivery_qids()
        or upload_pipeline.is_active
        or queue_lock.locked()
        or batch_lock.locked()
        or config_lock.locked()
        or queue_write_pending()
        or unhydrated_queue_stores()
    ):
        return "blocked"

    # All checks and task creation are synchronous on the same event loop.
    # The supervisor never writes queue data or restarts the container.
    state["next_restart"] = now + _QUEUE_RESTART_COOLDOWN
    state["missing_since"] = None
    _queue_worker_task = track_background_task(something(), name="queue_worker")
    LOGS.warning("[queue_health] Re-armed idle queue worker; existing queue and checkpoints retained.")
    return "rearmed"


async def supervise_queue_worker():
    """Lightweight in-process liveness check, independent of job duration."""
    state = {"missing_since": None, "next_restart": 0.0}
    loop = asyncio.get_running_loop()
    while not _terminating and not getattr(_bot, "shutting_down", False):
        await asyncio.sleep(_QUEUE_HEALTH_INTERVAL)
        try:
            _queue_worker_health_tick(state, loop.time())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGS.warning("[queue_health] Liveness check failed (%s)", type(exc).__name__)


async def onrestart():
    try:
        if sys.argv[1] == "restart":
            msg = "**Restarted!** "
        elif sys.argv[1].startswith("update"):
            s = sys.argv[1].split()[1]
            if s == "True":
                try:
                    from pathlib import Path
                    v = (await file_io(Path(version_file).read_text, encoding="utf-8", errors="replace")).strip() or "Unknown"
                except Exception:
                    v = "Unknown"
                msg = f"**Updated to >>>** `{v}`"
            else:
                msg = "**No major update found!**\n" f"`Bot restarted! {enmoji()}`"
        else:
            return
        chat_id, msg_id = map(int, sys.argv[2].split(":"))
        await tg_gate.execute(
            pyro.edit_message_text,
            chat_id,
            msg_id,
            msg,
            max_retries=2,
            max_wait=5.0,
            raise_on_flood=False,
        )
    except Exception as exc:
        await logger(exc)


async def onstart():
    try:
        if tg_gate.is_flooded(method="send"):
            LOGS.warning("[onstart] Skipping startup broadcast messages: Telegram 'send' cooldown active")
            return
        for i in conf.OWNER.split():
            try:
                await tg_gate.execute(
                    tele.send_message,
                    int(i),
                    f"**I'm {enquip()} {enmoji()}**",
                    max_retries=2,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        if conf.LOG_CHANNEL:
            me = await tg_gate.get_cached_user(pyro, "me")
            first_name = me.first_name if me else "Bot"
            await tg_gate.execute(
                tele.send_message,
                conf.LOG_CHANNEL,
                f"**{first_name} is {enquip()} {enmoji()}**",
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        dev = conf.DEV or conf.LOG_CHANNEL or int(conf.OWNER.split()[0])
        try:
            await tg_gate.execute(
                tele.send_message,
                dev,
                f"**Aria2:** `{'Online' if _bot.sas else 'Offline/Not_ready'}`"
                f"\n**Qbit:** `{'Online' if _bot.sqs else 'Offline/Not_ready'}`",
                max_retries=2,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception as exc:
            await logger(exc)
    except Exception as exc:
        await logger(exc)


async def _wait_shutdown(awaitable, deadline, cap):
    """Enforce a wall-clock budget even when cancellation must settle a write."""
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait(
            {task}, timeout=max(0.0, min(cap, deadline - asyncio.get_running_loop().time()))
        )
        if task in done:
            return task.result()
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    raise TimeoutError("Shutdown phase exceeded its deadline")


async def on_termination(exit_process: bool = True, *, send_goodbye: bool = True):
    global _terminating, _shutdown_deadline
    if _terminating:
        return
    _terminating = True
    global _shutdown_flush_failed
    _shutdown_flush_failed = False
    _bot.shutdown_flush_failed = False
    _bot.shutting_down = True
    _bot.started = False
    deadline = _shutdown_deadline = asyncio.get_running_loop().time() + SHUTDOWN_SECONDS
    drain_deadline = deadline - 2.0
    from bot.web import stop_dashboard
    from bot.workers.auto import maintenance

    from bot.utils import webhook_utils
    try:
        await _wait_shutdown(
            asyncio.gather(webhook_utils.stop(), stop_dashboard(), return_exceptions=True),
            drain_deadline, 1.0,
        )
    except TimeoutError:
        LOGS.warning("Dashboard or webhook shutdown exceeded its budget.")
    maintenance.stop()

    try:
        from bot.workers.auto.pipeline import upload_pipeline

        upload_pipeline.begin_shutdown()
    except Exception:
        upload_pipeline = None

    # Phase 1 (<=2.8s): cancel queue worker & stop active Stage 2 encoders (2.5s grace) + Stage 3 upload worker
    # in parallel while preserving any unfinished checkpoints in .job_journal.json + _bot.queue
    try:
        queue_tasks = _find_queue_worker_tasks()
        for qt in queue_tasks:
            qt.cancel()

        async def _await_queue_tasks():
            if queue_tasks:
                await asyncio.gather(*queue_tasks, return_exceptions=True)

        async def _stop_stage2_and_stage3():
            coros = [kill_all_active_encoders(grace_timeout=1.2)]
            if queue_tasks:
                coros.append(_await_queue_tasks())
            if upload_pipeline is not None:
                coros.append(upload_pipeline.shutdown(timeout=1.0, preserve_checkpoints=True))
            await asyncio.gather(*coros, return_exceptions=True)

        try:
            await _wait_shutdown(_stop_stage2_and_stage3(), drain_deadline, 2.8)
        except Exception as exc:
            LOGS.warning(f"[shutdown] Error stopping active encoders/pipeline: {exc}")

        try:
            cancel_prefetch(force=True)
        except Exception as exc:
            LOGS.warning(f"[shutdown] Error cancelling prefetch: {exc}")

        for sched_name, sched_obj in (("scheduler", scheduler), ("window_scheduler", window_scheduler)):
            try:
                if getattr(sched_obj, "running", False):
                    sched_obj.shutdown(wait=False)
            except Exception as exc:
                LOGS.warning(f"[shutdown] Error stopping {sched_name}: {exc}")

        # Phase 2: stop incoming client traffic before draining & final state flush so no handler races close_local_db().
        async def _send_goodbye():
            dead_msg = f"**I'm {enquip2()} {enmoji2()}**"
            if conf.LOG_CHANNEL:
                await tg_gate.execute(
                    tele.send_message,
                    conf.LOG_CHANNEL,
                    dead_msg,
                    max_retries=1,
                    max_wait=1.0,
                    raise_on_flood=False,
                )
            else:
                targets = []
                for i in conf.OWNER.split():
                    try:
                        targets.append(
                            tg_gate.execute(
                                tele.send_message,
                                int(i),
                                dead_msg,
                                max_retries=1,
                                max_wait=1.0,
                                raise_on_flood=False,
                            )
                        )
                    except Exception:
                        pass
                if targets:
                    await asyncio.gather(*targets, return_exceptions=True)

        async def _stop_client(client_name, client_obj):
            try:
                stop_fn = getattr(client_obj, "stop", None) or getattr(client_obj, "disconnect", None)
                if callable(stop_fn):
                    res = stop_fn()
                    if inspect.isawaitable(res):
                        await res
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                LOGS.debug(f"[shutdown] Error stopping {client_name}: {exc}")

        async def _close_http_pool():
            try:
                from bot.utils.http_pool import close_http_session

                await close_http_session()
            except ImportError:
                pass
            except Exception as exc:
                LOGS.debug(f"[shutdown] Error closing HTTP pool: {exc}")
            try:
                from bot.utils.public_http import close_public_http_session

                await close_public_http_session()
            except ImportError:
                pass
            except Exception as exc:
                LOGS.debug(f"[shutdown] Error closing public HTTP pool: {exc}")

        if send_goodbye:
            try:
                await _wait_shutdown(_send_goodbye(), drain_deadline, 0.7)
            except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - shutdown must finish
                LOGS.debug("Shutdown goodbye skipped: %s", exc)
        try:
            await _wait_shutdown(
                asyncio.gather(
                    _stop_client("pyro", pyro),
                    _close_http_pool(),
                    return_exceptions=True,
                ),
                drain_deadline, 1.5,
            )
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - shutdown must finish
            LOGS.debug("Client shutdown interrupted: %s", exc)

        # Phase 3 (<=1.5s): cancel remaining background tasks before flushing & closing DB
        try:
            await _wait_shutdown(cancel_background_tasks(timeout=1.5), drain_deadline, 1.5)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            LOGS.warning(f"[shutdown] Error draining background tasks: {exc}")

        # Phase 4 (<=2.0s): flush all persistent stores atomically before closing SQLite
        async def _flush_state() -> bool:
            global _shutdown_flush_failed
            import bot.utils.db_utils as _db_utils
            from bot.workers.handlers.settings import save_settings_store

            from bot.utils import local_db_utils

            failed = False
            use_mongo = bool(conf.DATABASE_URL)
            if _startup_settings_pending:
                LOGS.warning("[shutdown] Skipping settings flush: startup load has not completed.")
            elif use_mongo and local_db_utils.is_store_unhydrated("settings"):
                LOGS.warning("[shutdown] Skipping settings flush: MongoDB 'settings' is unhydrated.")
            else:
                try:
                    s_mirrors: list = []
                    s_res = await asyncio.to_thread(
                        _db_utils.buffered_config_write,
                        s_mirrors,
                        save_settings_store,
                    )
                    for m_data, m_db in s_mirrors:
                        _db_utils.schedule_mongo_mirror(m_data, m_db)
                    if s_res is False:
                        failed = True
                        LOGS.error("[shutdown] CRITICAL: save_settings_store returned False")
                except Exception as exc:
                    failed = True
                    LOGS.warning(f"[shutdown] Error saving settings store: {exc}")
            flush_tasks = []
            if not (use_mongo and any(local_db_utils.is_store_unhydrated(k) for k in ("queue", "queue_meta", "batches"))):
                flush_tasks.append(("queue_and_batches", _db_utils.save2db_queue_and_batches()))
            else:
                LOGS.warning("[shutdown] Skipping queue_and_batches flush: MongoDB key(s) unhydrated.")
            if not (use_mongo and local_db_utils.is_store_unhydrated("rss")):
                flush_tasks.append(("rss", _db_utils.save2db2(_bot.rss_dict, "rss")))
            else:
                LOGS.warning("[shutdown] Skipping rss flush: MongoDB 'rss' is unhydrated.")
            if not (use_mongo and local_db_utils.is_store_unhydrated("history")):
                flush_tasks.append(("history", _db_utils.save2db2(_bot.encode_history, "history")))
            else:
                LOGS.warning("[shutdown] Skipping history flush: MongoDB 'history' is unhydrated.")
            if not (use_mongo and local_db_utils.is_store_unhydrated("t_users")):
                flush_tasks.append(("temp_users", _db_utils.save2db2(False)))
            else:
                LOGS.warning("[shutdown] Skipping temp_users flush: MongoDB 't_users' is unhydrated.")
            if getattr(_bot, "quarantine", None) is not None:
                if _startup_quarantine_pending:
                    LOGS.warning("[shutdown] Skipping quarantine flush: startup load has not completed.")
                elif use_mongo and local_db_utils.is_store_unhydrated("quarantine"):
                    LOGS.warning("[shutdown] Skipping quarantine flush: MongoDB 'quarantine' is unhydrated.")
                else:
                    try:
                        from bot.utils import quarantine_utils

                        q_mirrors: list = []
                        await asyncio.to_thread(
                            _db_utils.buffered_config_write,
                            q_mirrors,
                            quarantine_utils.commit,
                            _bot.quarantine,
                            use_mongo,
                        )
                        for m_data, m_db in q_mirrors:
                            _db_utils.schedule_mongo_mirror(m_data, m_db)
                    except Exception as exc:
                        failed = True
                        LOGS.warning(f"[shutdown] Error saving quarantine store: {exc}")
            if getattr(_bot, "failed_jobs", None) is not None:
                if use_mongo and local_db_utils.is_store_unhydrated("failed_jobs"):
                    LOGS.warning("[shutdown] Skipping failed_jobs flush: MongoDB 'failed_jobs' is unhydrated.")
                else:
                    try:
                        from bot.workers.auto.transcode import persist_failed_jobs

                        fj_mirrors: list = []
                        fj_res = await asyncio.to_thread(
                            _db_utils.buffered_config_write,
                            fj_mirrors,
                            persist_failed_jobs,
                        )
                        for m_data, m_db in fj_mirrors:
                            _db_utils.schedule_mongo_mirror(m_data, m_db)
                        if fj_res is False:
                            failed = True
                            LOGS.error("[shutdown] CRITICAL: persist_failed_jobs returned False")
                    except Exception as exc:
                        failed = True
                        LOGS.warning(f"[shutdown] Error saving failed_jobs store: {exc}")
            # Persist opt-in local timelines within the existing shutdown budget.
            from bot.utils import job_timeline

            if job_timeline.is_enabled() and not (use_mongo and local_db_utils.is_store_unhydrated("job_timelines")):
                flush_tasks.append(("job_timelines", asyncio.to_thread(job_timeline.flush)))
            results = await asyncio.gather(
                *(coro for _, coro in flush_tasks), return_exceptions=True
            )
            for (name, _), res in zip(flush_tasks, results):
                if isinstance(res, BaseException) or res is False:
                    failed = True
                    LOGS.error(
                        "[shutdown] CRITICAL: failed to flush %s state before exit: %r",
                        name,
                        res,
                    )
            try:
                if not await _db_utils.flush_mongo_mirrors(timeout=1.5):
                    failed = True
                    LOGS.error("[shutdown] CRITICAL: failed to flush MongoDB mirrors before exit")
            except Exception:
                failed = True
                LOGS.exception("[shutdown] CRITICAL: error flushing MongoDB mirrors before exit")
            if failed:
                _shutdown_flush_failed = True
                _bot.shutdown_flush_failed = True
            return not failed

        try:
            await _wait_shutdown(_flush_state(), deadline, 2.0)
        except Exception as exc:
            _shutdown_flush_failed = True
            _bot.shutdown_flush_failed = True
            LOGS.error(
                "[shutdown] CRITICAL: timed out or failed flushing DB state before exit: %r",
                exc,
            )
    finally:
        from bot.utils.local_db_utils import close_local_db

        async def close_settled_local_db():
            from bot.utils.db_utils import wait_for_local_writes

            await wait_for_local_writes()
            await asyncio.to_thread(close_local_db)

        try:
            remaining = deadline - asyncio.get_running_loop().time()
            await _wait_shutdown(close_settled_local_db(), deadline, remaining)
        except (Exception, asyncio.CancelledError) as exc:
            LOGS.warning("Could not close local state: %s", exc)

        if exit_process:
            try:
                loop = asyncio.get_running_loop()
                loop.call_soon(loop.stop)
            except RuntimeError:
                sys.exit(0)


async def finish_drain():
    from bot import batch_lock, config_lock
    from bot.utils.db_utils import (
        flush_mongo_mirrors, queue_write_pending, reconcile_queue_writes,
        unhydrated_queue_stores,
    )
    from bot.utils.drain_state import drain_message
    from bot.utils.queue_utils import is_any_stage_active
    from bot.workers.auto import job_control
    from bot.workers.downloaders import dl_helpers

    def active_work():
        task = getattr(dl_helpers, "_cache_task", None)
        return (
            not _bot.draining
            or getattr(_bot, "abtest_active", False)
            or is_any_stage_active()
            or job_control.active is not None
            or bool(job_control.delivery_qids())
            or (task and not task.done())
        )

    if active_work():
        return False
    await reconcile_queue_writes()
    if active_work() or queue_write_pending() or not await flush_mongo_mirrors():
        return False
    # External handlers and pipeline callbacks can run during the database
    # awaits. Revalidate the idle/durable boundary immediately before
    # publishing a maintenance-ready state.
    if (
        active_work()
        or queue_write_pending()
        or unhydrated_queue_stores()
        or queue_lock.locked()
        or batch_lock.locked()
        or config_lock.locked()
    ):
        return False
    if "maintenance" not in _bot.paused:
        _bot.paused.append("maintenance")
    _bot.draining = False
    if _bot.drain_owner:
        try:
            await asyncio.wait_for(tele.send_message(_bot.drain_owner, drain_message("drained")), 3)
        except Exception:
            LOGS.warning("Drain completed. Telegram notification unavailable.")
    return True


async def maybe_complete_pause_after_current() -> bool:
    """When armed and no stage is active, pause the queue automatically and clear the flag."""
    from bot.startup.before import entime
    from bot.utils.queue_utils import is_any_stage_active
    from bot.workers.downloaders import dl_helpers

    if not getattr(_bot, "pause_after_current", False):
        return False
    task = getattr(dl_helpers, "_cache_task", None)
    if (
        getattr(_bot, "abtest_active", False)
        or is_any_stage_active()
        or (task and not task.done())
    ):
        return False
    _bot.pause_after_current = False
    entime.pause_indefinitely()
    if 0 not in _bot.paused:
        _bot.paused.insert(0, 0)
    LOGS.info("[pause_after_current] Active job finished; queue paused automatically.")
    owners = str(getattr(conf, "OWNER", "") or "").split()
    owner_id = None
    if owners:
        try:
            owner_id = int(owners[0])
        except ValueError:
            owner_id = None
    if owner_id:
        try:
            await tele.send_message(
                owner_id,
                "⏸ Active job finished — queue paused automatically. Use /pause off or Resume to continue.",
            )
        except Exception:
            pass
    return True


async def set_pause_after_current(enabled: bool) -> dict:
    """Arm or disarm one-click Pause After Current Job without interrupting active work."""
    from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

    armed = bool(enabled)
    _bot.pause_after_current = armed
    try:
        from bot.utils.bot_utils import encode_info as einfo

        active_qid = getattr(einfo, "queue_id", None)
    except Exception:
        active_qid = None
    reconcile_prefetch_with_queue(
        _bot.queue,
        active_qid=active_qid,
        pause_after_current=armed,
    )
    LOGS.info(
        "[pause_after_current] %s",
        "Armed — active job will finish, then queue will pause." if armed else "Disarmed.",
    )
    return {
        "ok": True,
        "pause_after_current": bool(_bot.pause_after_current),
        "paused": bool(_bot.paused),
    }


async def something():
    global _queue_worker_task
    try:
        _queue_worker_task = asyncio.current_task()
    except RuntimeError:
        pass
    try:
        while True:
            if getattr(_bot, "shutting_down", False):
                break
            try:
                from bot.utils.tg_gate import tg_gate

                if getattr(_bot, "draining", False):
                    await finish_drain()
                    await asyncio.sleep(1)
                    continue
                if getattr(_bot, "pause_after_current", False):
                    await maybe_complete_pause_after_current()
                    # At this job boundary an overlapping upload or cache
                    # cleanup may still be active. Drain it before admitting
                    # another job, rather than waiting for the pause flag
                    # to become the normal paused state.
                    if _bot.paused or getattr(_bot, "pause_after_current", False):
                        await asyncio.sleep(1)
                        continue
                global_wait = tg_gate.get_flood_wait_remaining()
                if global_wait > 0:
                    await asyncio.sleep(min(global_wait, 15.0))
                    continue

                from bot.workers.auto.pipeline import upload_pipeline
                from bot.workers.auto.transcode import (
                    get_next_processable_job,
                    get_next_retry_wake_seconds,
                )

                from bot.utils.db_utils import reconcile_queue_writes

                await reconcile_queue_writes()
                async with queue_lock:
                    q_id, _ = get_next_processable_job(_bot.queue)
                if not q_id:
                    # If queue has items ONLY in Stage 3 upload, sleep briefly (2s) so
                    # we stay responsive to newly queued jobs or retryable upload retries.
                    if upload_pipeline.is_active:
                        sleep_time = 2
                    else:
                        sleep_time = 30 if _bot.queue else 2
                    wake = get_next_retry_wake_seconds(_bot.queue)
                    await asyncio.sleep(min(sleep_time, wake) if wake is not None else sleep_time)
                    continue
                await thing()
            except asyncio.CancelledError:
                break
            except Exception as e:
                LOGS.error(f"[something] Worker error in queue loop: {e}", exc_info=True)
                await asyncio.sleep(5)
    finally:
        try:
            if _queue_worker_task is asyncio.current_task():
                _queue_worker_task = None
        except RuntimeError:
            pass


async def register_bot_commands(
    pyro_client,
    *,
    timeout: float = 10.0,
) -> bool:
    """Auto-register all bot commands with Telegram via `set_bot_commands`.

    Non-fatal: any timeout, FloodWait, or transient Telegram error is logged
    as WARNING and swallowed so bot startup can never be blocked or crashed.
    """
    if pyro_client is None or not callable(getattr(pyro_client, "set_bot_commands", None)):
        LOGS.warning("[BotCommands] Skipping command registration: invalid pyro client")
        return False
    if getattr(pyro_client, "is_connected", True) in (False, None):
        LOGS.debug("[BotCommands] Skipping command registration: pyro client is not connected")
        return False
    try:
        try:
            from wzgram.types import BotCommand
        except ImportError:
            from pyrogram.types import BotCommand

        from bot.utils.bot_commands import build_bot_commands

        suffix = (getattr(conf, "CMD_SUFFIX", "") or "").strip()
        pairs = build_bot_commands(suffix=suffix)
        commands = [BotCommand(command=cmd, description=desc) for cmd, desc in pairs]
        await asyncio.wait_for(pyro_client.set_bot_commands(commands), timeout=timeout)
        LOGS.info(f"[BotCommands] Registered {len(commands)} commands with Telegram")
        return True
    except Exception as exc:
        LOGS.warning(f"[BotCommands] Failed to register commands with Telegram: {exc}")
        return False


def _start_visual_model_warmup():
    # Only opt-in visual classification uses the already-existing queue grace.
    mode = getattr(_bot, "nsfw_visual_mode", "off")
    if getattr(_bot, "content_classifier_mode", "off") == "off" or mode not in ("balanced", "thorough"):
        return None
    from bot.utils.nsfw_visual import warm_visual_model

    return track_background_task(warm_visual_model(mode), name="nsfw_model_warmup")


async def prune_duplicate_queue_on_boot() -> int:
    """Safely prune duplicate pending queue entries on startup once state hydration completes."""
    from bot import batch_lock
    from bot.utils import db_utils, local_db_utils
    from bot.utils.history_utils import history_records_for_dedup
    from bot.utils.queue_utils import QueueSnapshot, bump_queue_version, get_protected_qids
    from bot.utils.ytdlp_utils import find_duplicate_queue_qids

    use_mongo = bool(conf.DATABASE_URL)
    if use_mongo and any(
        local_db_utils.is_store_unhydrated(k) for k in ("queue", "queue_meta", "batches")
    ):
        LOGS.warning(
            "[dedup] Skipping boot duplicate-queue prune: MongoDB queue/batch state is unhydrated."
        )
        return 0
    if not _bot.queue:
        return 0

    raw_scope = getattr(_bot, "queue_dedup_scope", "both")
    dedup_scope = str(raw_scope or "both").strip().lower()
    if dedup_scope not in ("both", "queue", "queue_only", "history", "history_only"):
        dedup_scope = "both"
    need_history = dedup_scope not in ("queue", "queue_only")
    history_unhydrated = use_mongo and local_db_utils.is_store_unhydrated("history")
    hist = getattr(_bot, "encode_history", None)
    seen_ids = (
        hist.get("seen_unique_ids")
        if (
            need_history
            and not history_unhydrated
            and isinstance(hist, dict)
            and isinstance(hist.get("seen_unique_ids"), dict)
        )
        else {}
    )
    hist_records = (
        () if (not need_history or history_unhydrated) else history_records_for_dedup()
    )

    async with queue_lock, batch_lock:
        if not _bot.queue:
            return 0
        protected = get_protected_qids(_bot.queue)
        dups = find_duplicate_queue_qids(
            _bot.queue,
            _bot.queue_meta,
            seen_ids,
            hist_records,
            protected_qids=protected,
            scope=dedup_scope,
        )
        if not dups:
            return 0
        before = QueueSnapshot(deleting=True)
        for qid in dups:
            _bot.queue.pop(qid, None)
            _bot.queue_meta.pop(qid, None)
            if isinstance(getattr(_bot, "batch_queue", None), dict):
                _bot.batch_queue.pop(qid, None)
        if not await before.persist(db_utils.save2db_queue_and_batches):
            LOGS.warning("[dedup] Failed persisting boot duplicate-queue prune; rolled back.")
            return 0
        try:
            from bot.workers.handlers.queue import sync_active_queue_uids

            sync_active_queue_uids()
        except Exception:
            pass
        bump_queue_version()
    LOGS.info("[dedup] Auto-pruned %d duplicate pending queue item(s) on boot.", len(dups))
    return len(dups)


_startup_settings_pending = False
_startup_quarantine_pending = False


async def on_startup():
    global _queue_worker_task, _startup_settings_pending, _startup_quarantine_pending
    _bot.started = False
    _startup_settings_pending = True
    _startup_quarantine_pending = True
    loop = asyncio.get_running_loop()
    for signame in ("SIGINT", "SIGTERM", "SIGABRT"):
        try:
            sig = getattr(signal, signame, None)
            if sig is not None:
                loop.add_signal_handler(
                    sig,
                    lambda: track_background_task(on_termination(), name="on_termination"),
                )
        except (NotImplementedError, AttributeError, RuntimeError):
            pass

    from bot.utils.db_utils import unhydrated_queue_stores

    blocked = unhydrated_queue_stores()
    if blocked:
        raise RuntimeError(f"MongoDB queue hydration incomplete: {', '.join(blocked)}")

    from bot.workers.handlers.e_callbacks import log_callback_registry
    log_callback_registry()
    from bot.utils.download_utils import startup_downloads

    await startup_downloads()
    scheduler.start()
    try:
        from bot.workers.handlers.settings import init_settings_on_startup

        init_settings_on_startup()
        _startup_settings_pending = False
    except Exception as _set_exc:
        LOGS.warning(f"[startup] Failed to initialize live settings: {_set_exc}")
    from bot.utils.quarantine_utils import load as load_quarantine
    from bot.workers.auto.transcode import load_failed_jobs_from_disk

    if not _bot.failed_jobs:
        load_failed_jobs_from_disk()
    try:
        load_quarantine()
        _startup_quarantine_pending = False
    except (OSError, TypeError, ValueError) as error:
        LOGS.warning("Could not load quarantine: %s", error)
    try:
        await prune_duplicate_queue_on_boot()
    except Exception as _dup_exc:
        LOGS.warning("[dedup] Boot duplicate-queue prune failed: %s", _dup_exc)
    init_encode_window_on_startup()
    init_daily_digest_on_startup()
    from bot.web import start_dashboard
    from bot.workers.auto import maintenance

    maintenance.configure(scheduler)
    from bot.utils import alerts_hub, webhook_utils
    await webhook_utils.load()
    await alerts_hub.load()
    await start_dashboard()
    track_background_task(autostat(), name="autostat")
    if len(sys.argv) == 3:
        await onrestart()
    else:
        await asyncio.sleep(1)
        await onstart()
    await register_bot_commands(pyro)
    await entime.start()
    ejob.reset(force=True)
    try:
        _start_visual_model_warmup()
    except Exception:
        LOGS.warning("[startup] Optional visual model warmup could not start.")
    await asyncio.sleep(30)
    worker = _queue_worker_task = track_background_task(something(), name="queue_worker")
    await asyncio.sleep(0)
    if worker.done():
        worker.result()
        raise RuntimeError("Queue worker stopped during startup")
    if not _bot.shutting_down:
        _bot.started = True
        track_background_task(supervise_queue_worker(), name="queue_worker_health")
