"""Unified CLI entry point for UI, probe, record, selfcheck, audio test, replay, and map index build."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
import sys
import time
import zipfile

from . import __version__
from .audio import VoiceAnnouncer
from .config import DEFAULT_CONFIG_PATH, PROJECT_ROOT, AppConfig
from .diagnostics import export_diagnostics_bundle, sanitize_text, setup_app_logging
from .engine import CoreEngine
from .map_builder import MapIndexBuilder, detect_ets2_environment
from .map_index import MapIndex
from .models import TrafficLightState
from .plugin_ops import resolve_stage_dir
from .replay import replay_session_file
from .voice_pack import VoicePackManager
from .win_shm import SingleInstanceGuard, is_process_running


logger = logging.getLogger(__name__)


def _setup_logging(verbose: bool = False) -> None:
    setup_app_logging(verbose=verbose)


def _cmd_selfcheck(cfg: AppConfig, *, report_file: str | None = None) -> int:
    out_lines: list[str] = []

    def _emit(line: str) -> None:
        line = sanitize_text(line)
        out_lines.append(line)
        if sys.stdout is not None:
            print(line)

    _emit(f"=== RHODES NAV · ETS2 信号灯助手 v{__version__} 自检 ===")
    _emit(f"Python: {sys.version.split()[0]} (64-bit={sys.maxsize > 2**32}, frozen={getattr(sys, 'frozen', False)})")
    eff_mode = cfg.effective_map_runtime_mode
    mode_desc = {
        "standard": "标准模式（完整可信地图索引 · 保守策略）",
        "smart_compat": "智能兼容模式（实验性 · cautious_partial 自动降级与恢复）",
        "pure_sdk": "地图兼容模式（纯 SDK，静态地图索引已隔离）",
    }.get(eff_mode, eff_mode)
    _emit(f"运行模式: {mode_desc}")
    _emit(
        f"配置校验: 通过 (lead={cfg.lead_time_sec}s, latency_comp={cfg.audio_latency_sec}s, "
        f"stop<{cfg.stop_speed_kmh}km/h for {cfg.stop_hold_sec}s, greenwave={cfg.greenwave_enabled}, "
        f"speed_assist={cfg.speed_assist_enabled}[road={cfg.road_limit_notice_enabled},voice={cfg.road_limit_voice_enabled},overspeed={cfg.overspeed_visual_enabled}], "
        f"map_runtime_mode={eff_mode}, map_compat_mode={cfg.map_compat_mode}, cross_file_policy={cfg.cross_file_policy})"
    )
    _emit(f"ETS2 进程运行中: {'是' if is_process_running('eurotrucks2.exe') else '否'}")

    # Check MP3 decoding capability
    try:
        import miniaudio  # type: ignore[import-not-found]
        _emit(f"MP3 解码后端: miniaudio {getattr(miniaudio, '__version__', 'ready')} (已内置)")
    except Exception:
        _emit("MP3 解码后端: 未找到 miniaudio（仅回退系统 ffmpeg）")

    # Environment & Map index check
    env = detect_ets2_environment(
        game_dir_override=cfg.ets2_game_dir, docs_dir_override=cfg.ets2_docs_dir,
        approved_mod_environment=cfg.approved_mod_environment,
    )
    _emit(f"自动识别 ETS2 版本: {env.game_version or '未检测到'} | 已识别档案: {bool(env.active_profile)} | 档案数: {len(env.archives)}")
    db_path = cfg.resolve_path(cfg.map_index_path)
    if cfg.map_compat_mode:
        _emit(
            f"本地地图索引: 已隔离（纯 SDK 兼容模式；磁盘原索引文件{'存在并保留' if db_path.exists() else '不存在'}）"
        )
    else:
        idx = MapIndex.load_runtime(db_path, env)
        if idx.is_loaded:
            _emit(
                f"本地地图索引: 就绪 ({idx.index_version_tag} | index_mode={idx.index_mode} | "
                f"risk={idx.unknown_override_risk} | 隔离扇区={len(idx.untrusted_sectors)}) | "
                f"节点={idx.meta.get('node_count')} 道路={idx.meta.get('road_count')} "
                f"信号灯路口={idx.meta.get('traffic_light_prefab_count')} "
                f"限速标志={idx.meta.get('speed_sign_count', '0')} "
                f"(提前预警={'可用' if idx.has_speed_signs and idx.speed_sign_integrity != 'untrusted' and (idx.unknown_override_risk != 'cross_file_possible' or cfg.allow_partial_map_index) else '受限'})"
            )
        else:
            _emit(f"本地地图索引: 未就绪 ({idx.load_error}) -> 可运行 --mode build-map 或在界面点击「重建地图索引」")
        idx.close()

    # Voice pack check
    vm = VoicePackManager(
        cfg.resolve_path(cfg.voice_packs_dir),
        active_pack_id=cfg.active_voice_pack,
        missing_fallback=cfg.voice_missing_fallback,
        speech_mode=cfg.greenwave_speech_mode,
        legacy_ready_wav=cfg.resolve_path(cfg.audio_path),
    )
    pack = vm.get_pack()
    if pack is not None:
        _emit(
            f"当前语音包: {pack.name} ({pack.pack_id}) | 片段={len(pack.clips)} | "
            f"绿波动作缺失={pack.missing_greenwave_action_keys()} | "
            f"限速语音缺失={pack.missing_speed_limit_keys()} | "
            f"缺失核心={pack.missing_core_keys()}"
        )
    else:
        _emit("当前语音包: 未就绪")

    # Check staged plugin DLLs (version-aware external vendor/ets2la_sdk_* lookup)
    stage_dir, staged_ver, ver_ok = resolve_stage_dir(env.game_version)
    _emit(f"暂存区插件检查 ({stage_dir.relative_to(PROJECT_ROOT) if stage_dir.is_relative_to(PROJECT_ROOT) else stage_dir} | 适配={staged_ver} | 版本匹配={'是' if ver_ok else '否'}):")
    for dll in ("ets2la_plugin.dll", "scs-telemetry.dll"):
        p = stage_dir / dll
        if p.exists():
            h = hashlib.sha256(p.read_bytes()).hexdigest().upper()
            _emit(f"  [OK] {dll} ({p.stat().st_size} B) SHA256={h[:16]}...")
        else:
            _emit(f"  [缺失] {dll}")

    game_plugins = (env.game_dir / "bin" / "win_x64" / "plugins") if env.game_dir else Path(
        r"D:\SteamLibrary\steamapps\common\Euro Truck Simulator 2\bin\win_x64\plugins"
    )
    if game_plugins.exists():
        dlls = sorted(p.name for p in game_plugins.glob("*.dll"))
        _emit(f"游戏插件目录当前 DLL: {dlls}")
        has_both = "ets2la_plugin.dll" in dlls and "scs-telemetry.dll" in dlls
        _emit(f"ETS2LA 1.62 数据源就绪: {'是' if has_both else '否 (需用户授权后部署)'}")

    sample = PROJECT_ROOT / "samples" / "synthetic_ab_demo.jsonl"
    if sample.exists():
        rep = replay_session_file(
            sample,
            config=cfg,
            seed_verified_timings={"IX_0_-50": ("red_yellow_verified", 2.0)},
        )
        _emit(f"合成样本回放校验: frames={rep.total_frames}, triggers={rep.trigger_count}, A/B同显帧={rep.preview_both_ab_frames}")

    _emit("=== 自检完成 ===")
    if report_file:
        Path(report_file).write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return 0


def _safe_print(msg: str) -> None:
    if sys.stdout is not None:
        try:
            print(sanitize_text(msg), flush=True)
        except Exception:
            pass


def _cmd_build_map(cfg: AppConfig, *, allow_partial: bool = False) -> int:
    env = detect_ets2_environment(
        game_dir_override=cfg.ets2_game_dir, docs_dir_override=cfg.ets2_docs_dir,
        approved_mod_environment=cfg.approved_mod_environment,
    )
    _safe_print(f"检测到 ETS2 {env.game_version}，共 {len(env.archives)} 个档案。")
    if env.needs_review:
        _safe_print("请在程序界面确认异常模组：" + "、".join(env.mod_issues))
        return 1
    logger.info(
        "CLI build-map start: game_version=%s archives=%d allow_partial=%s",
        env.game_version or "unknown",
        len(env.archives),
        allow_partial,
    )
    db_path = cfg.resolve_path(cfg.map_index_path)
    builder = MapIndexBuilder(db_path)

    def _prog(st) -> None:
        _safe_print(f"  [{st.progress_pct:5.1f}%] {st.stage}")

    st = builder.build_sync(env=env, allow_partial=allow_partial, on_progress=_prog)
    summary = (
        f"构建结果: {st.state} ({st.index_mode}) | 耗时 {st.build_sec:.2f}s | 大小 {st.db_size_bytes / 1024 / 1024:.2f} MB | "
        f"节点={st.node_count} 道路={st.road_count} Prefab={st.prefab_count} 信号灯路口={st.traffic_light_prefab_count} "
        f"缺失/隔离扇区={len(st.missing_sectors)} 不可信路口={st.untrusted_prefab_count} 不可信道路={st.untrusted_road_count}"
    )
    _safe_print(summary)
    logger.info("CLI build-map finished: %s", summary)
    if st.warnings:
        for w in st.warnings:
            _safe_print(f"兼容性提示: {w}")
            logger.warning("CLI build-map warning: %s", w)
    if st.error:
        _safe_print(f"失败原因: {st.error}")
        if st.failure_report_path:
            _safe_print(f"专项诊断报告: {st.failure_report_path}")
        logger.error("CLI build-map failed: %s (report=%s)", st.error, st.failure_report_path or "-")
        return 1
    return 0


def _cmd_export_diagnostics(cfg: AppConfig, *, out_path: str | None = None) -> int:
    ok, zip_path, msg = export_diagnostics_bundle(output_path=out_path, cfg=cfg)
    _safe_print(msg)
    if ok:
        logger.info("Exported diagnostics bundle: %s", zip_path)
        return 0
    logger.error("Diagnostics export failed: %s", msg)
    return 1


def _cmd_test_audio(cfg: AppConfig, *, event: str = "ready", kmh: int | None = None, speech_mode: str | None = None) -> int:
    vm = VoicePackManager(
        cfg.resolve_path(cfg.voice_packs_dir),
        active_pack_id=cfg.active_voice_pack,
        missing_fallback=cfg.voice_missing_fallback,
        speech_mode=cfg.greenwave_speech_mode,
        legacy_ready_wav=cfg.resolve_path(cfg.audio_path),
    )
    items_to_play: list[tuple[str, int | None]]
    if event == "greenwave_v2_all":
        items_to_play = [
            ("greenwave_accelerate", None),
            ("greenwave_hold", None),
            ("greenwave_decelerate", None),
        ]
    elif event == "speed_limit_all":
        items_to_play = [(f"speed_limit_ahead", v) for v in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120)] + [
            ("speed_limit_ahead", 35),
            ("speed_limit_ahead", 130),
            ("speed_limit_current", 60),
            ("speed_limit_current", 35),
        ]
    else:
        items_to_play = [(event, kmh if event in ("greenwave_speed", "speed_limit_ahead", "speed_limit_current") else None)]
    announcer = VoiceAnnouncer(cfg.resolve_path(cfg.audio_path), dry_run=False)
    all_ok = True
    for idx, (ev, ev_kmh) in enumerate(items_to_play):
        clip = vm.resolve_event(ev, kmh=ev_kmh, speech_mode=speech_mode)
        if clip is None:
            print(f"无可用音频素材: event={ev} kmh={ev_kmh} mode={speech_mode}")
            all_ok = False
            continue
        print(f"正在试听 [{idx + 1}/{len(items_to_play)}]: {clip.resolved_label} ({clip.source_kind}, {clip.duration_ms:.1f} ms)")
        res = announcer.play_blocking_test(clip=clip)
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        if not res.played:
            all_ok = False
        if idx < len(items_to_play) - 1:
            time.sleep(0.35)
    return 0 if all_ok else 1


def _cmd_probe_or_record(cfg: AppConfig, *, record_only: bool, duration_sec: float | None) -> int:
    guard = SingleInstanceGuard(
        r"Local\ETS2GreenLightProbeMutex" if record_only else r"Local\ETS2GreenLightAssistantMutex"
    )
    if not guard.acquire():
        print("已有同类实例正在运行，已阻止重复启动。")
        return 2

    engine = CoreEngine(cfg, dry_run_audio=record_only, enable_recording=True)
    if record_only:
        engine.update_settings(voice_enabled=False, greenwave_voice_enabled=False)

    print("=== 欧卡2 信号灯只读探针 / 自动采样模式 ===")
    print(f"会话文件: {engine.recorder.file_path}")
    print(f"地图索引: {engine.map_index.index_version_tag}")
    print("等待游戏连接中... 按 Ctrl+C 安全停止并生成回放摘要。")

    t_start = time.monotonic()
    last_print = 0.0
    period = 1.0 / max(1.0, cfg.sample_hz)

    try:
        while True:
            now = time.monotonic()
            fr = engine.step_once(now_mono=now)

            if now - last_print >= 1.0:
                last_print = now
                tel = fr.telemetry
                sems = fr.semaphores
                print(
                    f"[{now - t_start:6.1f}s] 遥测={tel.status.value}({tel.reason}) "
                    f"速度={tel.speed_kmh:5.1f}km/h 限速={tel.speed_limit_mps*3.6:4.0f} 暂停={tel.paused} | "
                    f"灯={sems.status.value}({len(sems.items)}) 路线={fr.route.status.value}({len(fr.route.nodes)}) | "
                    f"状态机={fr.decision.state_name}"
                )
                print(f"  L1: {fr.preview.current.format_line()}")
                print(f"  L2: {fr.preview.next_intersection.format_line()}")
                if fr.green_wave.active:
                    print(f"  GW: {fr.green_wave.display_text} ({fr.green_wave.basis_text})")
                if not record_only and fr.match.candidates:
                    for c in fr.match.candidates[:4]:
                        mark = "*" if c.selected else " "
                        print(
                            f"   {mark} lamp={c.lamp_id:<6} {TrafficLightState.label_zh(c.state):<6} "
                            f"rem={c.time_remaining:5.1f}s dist={c.distance_m:5.1f}m "
                            f"ahead={c.ahead_m:5.1f}m lat={c.lateral_m:+5.1f}m ang={c.facing_angle_deg:5.1f}° ({c.reason})"
                        )

            if duration_sec is not None and (now - t_start) >= duration_sec:
                break

            sleep_for = max(0.01, period - (time.monotonic() - now))
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        print("\n收到停止信号，正在安全关闭...")
    finally:
        engine.stop()
        # The queued tail can rotate the last segment during shutdown.
        rec_path = engine.recorder.file_path
        guard.release()

    if rec_path and rec_path.exists():
        rep = replay_session_file(rec_path, config=cfg)
        print("\n" + rep.format_summary_zh())
    return 0


def _cmd_ui(cfg: AppConfig, *, mutex_name: str | None = None, health: str | None = None,
            portable_config: bool = True) -> int:
    guard = SingleInstanceGuard(mutex_name or r"Local\ETS2GreenLightAssistantMutex")
    if not guard.acquire():
        msg = "RHODES NAV 信号灯助手已在运行中。\n\n请在 Windows 任务栏点击图标，或按 Ctrl + Alt + S 呼出设置窗口。"
        if sys.stdout is not None:
            print(msg)
        try:
            import tkinter as tk
            from tkinter import messagebox

            r = tk.Tk()
            r.withdraw()
            r.attributes("-topmost", True)
            messagebox.showinfo("RHODES NAV 已在运行", msg)
            r.destroy()
        except Exception:
            pass
        return 2
    try:
        from .ui import GreenLightWindow

        engine = CoreEngine(cfg)
        win = GreenLightWindow(engine, cfg)
        win.updates.portable_config = portable_config
        if health:
            from .update_install import report_ready
            win.root.after(1200, report_ready, win, health)
        win.run()
        return 0
    finally:
        guard.release()


def _cmd_replay(cfg: AppConfig, input_path: str, json_out: str | None) -> int:
    idx = None
    if not cfg.map_compat_mode:
        env = detect_ets2_environment(
            game_dir_override=cfg.ets2_game_dir, docs_dir_override=cfg.ets2_docs_dir,
            approved_mod_environment=cfg.approved_mod_environment,
        )
        idx = MapIndex.load_runtime(cfg.resolve_path(cfg.map_index_path), env)
    try:
        rep = replay_session_file(input_path, config=cfg, map_index=idx if idx and idx.is_loaded else None)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"读取行车日志失败：{sanitize_text(str(exc))}")
        return 1
    finally:
        if idx is not None:
            idx.close()
    print(rep.format_summary_zh())
    if json_out:
        Path(json_out).write_text(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON 报告已保存至: {json_out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RHODES NAV · ETS2 信号灯助手（停车提前播报 / 路线预览 / 绿波车速 / 自定义语音）")
    parser.add_argument(
        "--mode",
        choices=("ui", "probe", "record", "selfcheck", "test-audio", "replay", "build-map", "export-diagnostics"),
        default="ui",
        help="运行模式",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--input", help="replay 模式输入历史 JSONL、任一会话分段或行车日志 ZIP")
    parser.add_argument("--json-out", help="replay 模式输出 JSON 报告路径")
    parser.add_argument("--out", default=None, help="export-diagnostics 模式输出的诊断压缩包路径")
    parser.add_argument("--duration", type=float, default=None, help="probe/record 模式限时运行秒数")
    parser.add_argument(
        "--event",
        default="ready",
        choices=(
            "toll_ahead",
            "ready",
            "hold_speed",
            "greenwave_hold",
            "greenwave_accelerate",
            "greenwave_decelerate",
            "greenwave_v2_all",
            "greenwave_speed",
            "speed_limit_ahead",
            "speed_limit_current",
            "speed_limit_all",
        ),
        help="test-audio 试听事件",
    )
    parser.add_argument("--kmh", type=int, default=40, help="test-audio 绿波时速示例 (如 40 或 45)")
    parser.add_argument("--speech-mode", default=None, choices=("auto", "full_only", "stitch_only"), help="test-audio 报数方式")
    parser.add_argument("--report-file", default=None, help="selfcheck 模式将自检报告写入指定文本文件")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="build-map 模式允许隔离受保护/缺失资源并生成 Schema v2.3 部分索引（默认严格模式）",
    )
    parser.add_argument("--mutex-name", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--update-health", help=argparse.SUPPRESS)
    updates = parser.add_mutually_exclusive_group()
    updates.add_argument("--check-update", action="store_true", help="主动检查 Gitee，仅查询")
    updates.add_argument("--verify-release", type=Path, metavar="DIR", help="离线验证当前版本四个发行附件")
    parser.add_argument("--verbose", action="store_true", help="启用调试日志")

    args = parser.parse_args(argv)
    if args.check_update or args.verify_release:
        from .update_client import Client
        from .update_release import TAG, UpdateError, verify_files
        report = {"local": TAG}
        try:
            if args.verify_release:
                archive = verify_files(args.verify_release, TAG)
                report.update(verified=True, filename=archive.name, size=archive.stat().st_size)
            else:
                remote, offer = Client().check()
                report.update(remote=remote, available=bool(offer), size=offer.size if offer else 0)
        except UpdateError as exc:
            report["error"] = str(exc)
        except OSError:
            report["error"] = "无法读取完整发行附件"
        raw = json.dumps(report, ensure_ascii=False)
        if args.report_file:
            Path(args.report_file).write_text(raw, encoding="utf-8")
        if sys.stdout:
            print(raw)
        return int("error" in report)

    _setup_logging(verbose=args.verbose)
    logger.info(
        "RHODES NAV v%s startup (mode=%s, frozen=%s, py=%s)",
        __version__,
        args.mode,
        getattr(sys, "frozen", False),
        sys.version.split()[0],
    )
    cfg = AppConfig.load(args.config)

    if args.mode == "selfcheck":
        return _cmd_selfcheck(cfg, report_file=args.report_file)
    if args.mode == "build-map":
        return _cmd_build_map(cfg, allow_partial=bool(args.allow_partial))
    if args.mode == "export-diagnostics":
        return _cmd_export_diagnostics(cfg, out_path=args.out)
    if args.mode == "test-audio":
        return _cmd_test_audio(cfg, event=args.event, kmh=args.kmh, speech_mode=args.speech_mode)
    if args.mode == "probe":
        return _cmd_probe_or_record(cfg, record_only=False, duration_sec=args.duration)
    if args.mode == "record":
        return _cmd_probe_or_record(cfg, record_only=True, duration_sec=args.duration)
    if args.mode == "replay":
        if not args.input:
            parser.error("--mode replay 需要指定 --input <会话 JSONL 或行车日志 ZIP>")
        return _cmd_replay(cfg, args.input, args.json_out)
    return _cmd_ui(cfg, mutex_name=args.mutex_name, health=args.update_health,
                   portable_config=Path(args.config).resolve() == DEFAULT_CONFIG_PATH)


if __name__ == "__main__":
    raise SystemExit(main())
