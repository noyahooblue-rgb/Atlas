"""命令行入口：python -m precheck <子命令> ...

退出码约定（全部子命令一致）：
  0  正常通过
  1  检查不通过（差异 / 门禁拦截 / 批准作废 / 脱敏命中 / 越界 / 钩子拦截等）
  2  参数错误、读文件错误等预期内失败（不打印堆栈）
"""

import argparse
import sys

from . import __version__
from .errors import PrecheckError
from . import approvals
from . import diffstat as diffstat_mod
from . import fingerprint
from . import gate_lint
from . import junit_tally
from . import receipt
from . import redline_guard
from . import relay
from . import skill_backup
from . import test_static_check
from . import whitelist


def _configure_output(encoding):
    """把 stdout/stderr 切到指定编码且永不因编码抛错（Windows 控制台）。"""
    if not encoding:
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding=encoding, errors="replace")
            except (ValueError, OSError):
                pass


def _out(text=""):
    sys.stdout.write(text + "\n")


def _err(text=""):
    sys.stderr.write(text + "\n")


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true",
                        help="以 JSON 输出结果（给其他脚本用）")
    common.add_argument("--encoding", default="utf-8",
                        help="输出编码，默认 utf-8")

    parser = argparse.ArgumentParser(
        prog="precheck",
        description="提交前检查工具包：文件指纹、用例对账、改动量统计与闭环门禁")
    parser.add_argument("--version", action="version",
                        version="precheck %s" % __version__)
    sub = parser.add_subparsers(dest="command", required=True)

    # --- 原有 4 个子命令 ---
    p_snap = sub.add_parser("snapshot", parents=[common],
                            help="对一组文件/目录生成 sha256 指纹清单")
    p_snap.add_argument("paths", nargs="+",
                        help="文件、目录或通配模式（可多个）")
    p_snap.add_argument("-o", "--output", default=None,
                        help="清单输出路径（默认 precheck-snapshot.json）")
    p_snap.add_argument("--label", default=None, help="清单说明文字")
    p_snap.add_argument("--exclude", action="append", default=[],
                        help="排除模式，可多次使用，如 --exclude target/")
    p_snap.add_argument("--strip-fenced", action="append", default=[],
                        metavar="NAME",
                        help="记录正文指纹时剥离 info 字符串为 NAME 的围栏代码块")

    p_verify = sub.add_parser("verify", parents=[common],
                              help="按清单复核当前文件")
    p_verify.add_argument("manifest", help="snapshot 生成的清单文件")
    p_verify.add_argument("--base", default=None,
                          help="把清单里的文件按相对路径在此目录下复核")

    p_tally = sub.add_parser("junit-tally", parents=[common],
                             help="JUnit XML 报告用例对账")
    p_tally.add_argument("paths", nargs="+",
                         help="报告文件或目录（可多个）")
    p_tally.add_argument("--expect-tests", type=int, default=None)
    p_tally.add_argument("--expect-failures", type=int, default=None)
    p_tally.add_argument("--expect-errors", type=int, default=None)
    p_tally.add_argument("--expect-skipped", type=int, default=None)

    p_diff = sub.add_parser("diffstat", parents=[common],
                            help="git 工作区改动量统计（只读）")
    p_diff.add_argument("paths", nargs="+", help="git 工作区路径（可多个）")
    p_diff.add_argument("--base", default="HEAD",
                        help="行数统计基线（单个版本引用），默认 HEAD；不能以 - 开头")
    p_diff.add_argument("--include", action="append", default=[])
    p_diff.add_argument("--exclude", action="append", default=[])
    p_diff.add_argument("--declared", default=None, metavar="FILE")
    p_diff.add_argument("--java-classes", action="store_true")

    # --- 1. gate-lint ---
    p_gl = sub.add_parser("gate-lint", parents=[common],
                          help="规格工作流门禁预演（只读，必须指定 --stage 或 --rules）")
    p_gl.add_argument("spec_dir", help="规格目录路径")
    p_gl.add_argument("--stage", default=None,
                      help="目标阶段（默认支持 analyze|design|build|delivery 或自定义映射别名）")
    p_gl.add_argument("--stage-map", default=None,
                      help="自定义阶段映射 JSON 文件路径")
    p_gl.add_argument("--rules", action="append", default=[],
                      help="显式指定检查规则编号（逗号分隔，可多次传参）")
    p_gl.add_argument("--strip-fenced", action="append", default=[],
                      help="正文哈希剥离的审批块名（默认 stage-approvals）")
    p_gl.add_argument("-o", "--output", default=None,
                      help="可选：将结果写入指定新文件")

    # --- 2. approve-record / approve-verify ---
    p_ar = sub.add_parser("approve-record", parents=[common],
                          help="记录批准时的两步规范化正文哈希、审批块哈希与双仓提交号")
    p_ar.add_argument("ledger", help="新台账 JSON 输出路径")
    p_ar.add_argument("--doc", action="append", required=True,
                      help="待记录的规格文档路径（可多次指定）")
    p_ar.add_argument("--approval-id", required=True,
                      help="批准号（必须匹配 D-\\d{3,}）")
    p_ar.add_argument("--approver", required=True, help="批准角色/岗位")
    p_ar.add_argument("--date", dest="approved_date", default=None,
                      help="批准日期 YYYY-MM-DD（默认当天）")
    p_ar.add_argument("--code-commit", required=True, help="代码仓提交号")
    p_ar.add_argument("--spec-commit", required=True, help="规格仓提交号")
    p_ar.add_argument("--base", default=None, help="规格文档基目录")
    p_ar.add_argument("--strip-fenced", action="append", default=[],
                      help="剥离审批块名称（默认 stage-approvals）")

    p_av = sub.add_parser("approve-verify", parents=[common],
                          help="复核批准台账与当前文档正文/审批块/双仓提交号（只读）")
    p_av.add_argument("ledger", help="approvals.json 台账路径")
    p_av.add_argument("--base", default=None, help="文档基目录")
    p_av.add_argument("--code-commit", default=None, help="当前代码仓提交号")
    p_av.add_argument("--spec-commit", default=None, help="当前规格仓提交号")
    p_av.add_argument("--code-repo", default=None, help="代码仓目录（只读查 HEAD）")
    p_av.add_argument("--spec-repo", default=None, help="规格仓目录（只读查 HEAD）")
    p_av.add_argument("-o", "--output", default=None, help="将结果写入指定新文件")

    # --- 3. relay pack / unpack ---
    p_relay = sub.add_parser("relay", parents=[common],
                             help="一键往返打包/解包与脱敏红线检查")
    relay_sub = p_relay.add_subparsers(dest="relay_cmd", required=True)

    p_rpack = relay_sub.add_parser("pack", parents=[common],
                                   help="脱敏扫描通过后打包 outbox 并生成一屏决策卡")
    p_rpack.add_argument("outbox", help="待外带目录（outbox）")
    p_rpack.add_argument("-o", "--output", required=True, help="输出新 zip 路径")
    p_rpack.add_argument("--rules", default=None, help="自定义脱敏规则 JSON")
    p_rpack.add_argument("--gitleaks-bin", default=None, help="gitleaks 可执行文件路径（缺省按 PATH/环境变量查找）")
    p_rpack.add_argument("--gitleaks-config", default=None, help="gitleaks 规则配置 TOML（默认 precheck/rules/gitleaks-extra.toml）")
    p_rpack.add_argument("--card-out", default=None, help="额外输出一屏决策卡新文件路径")
    p_rpack.add_argument("--meta", default=None, help="决策卡元数据 JSON")
    p_rpack.add_argument("--max-card-lines", type=int, default=35,
                         help="一屏决策卡最大行数上限（默认 35）")

    p_runpack = relay_sub.add_parser("unpack", parents=[common],
                                     help="安全解包到 inbox 并复检脱敏红线")
    p_runpack.add_argument("bundle", help="打包 zip 路径")
    p_runpack.add_argument("-o", "--output", required=True, help="目标 inbox 空目录/新目录")
    p_runpack.add_argument("--rules", default=None, help="自定义脱敏规则 JSON")
    p_runpack.add_argument("--gitleaks-bin", default=None, help="gitleaks 可执行文件路径")
    p_runpack.add_argument("--gitleaks-config", default=None, help="gitleaks 规则配置 TOML")

    # --- 4. whitelist-check / receipt-check / skill-backup / skill-restore ---
    p_wl = sub.add_parser("whitelist-check", parents=[common],
                          help="小改动白名单与禁区核对（只读）")
    p_wl.add_argument("repo_dir", help="git 仓库目录")
    p_wl.add_argument("--declared", required=True, help="声明白名单文件路径")
    p_wl.add_argument("--base", default="HEAD", help="比较基线（默认 HEAD）")
    p_wl.add_argument("--config", default=None, help="阈值与禁区配置 JSON")
    p_wl.add_argument("--max-files", type=int, default=None,
                      help="覆盖小改动最大文件数（默认由配置决定，阈值待定）")
    p_wl.add_argument("--max-lines", type=int, default=None,
                      help="覆盖小改动最大行数（默认由配置决定，阈值待定）")
    p_wl.add_argument("-o", "--output", default=None, help="将结果写入指定新文件")

    p_rc = sub.add_parser("receipt-check", parents=[common],
                          help="测试回执与验收映射核对（只读）")
    p_rc.add_argument("receipt", help="receipt.json 路径")
    p_rc.add_argument("--test-plan", required=True, help="测试方案 Markdown 路径")
    p_rc.add_argument("--code-commit", default=None, help="期望绑定的代码提交号")
    p_rc.add_argument("-o", "--output", default=None, help="将结果写入指定新文件")

    p_sb = sub.add_parser("skill-backup", parents=[common],
                          help="技能目录整包备份并记录全量 SHA-256")
    p_sb.add_argument("skill_dir", help="技能目录")
    p_sb.add_argument("-o", "--output", required=True, help="输出新 zip 备份路径")
    p_sb.add_argument("--manifest", required=True, help="输出新清单 JSON 路径")

    p_sr = sub.add_parser("skill-restore", parents=[common],
                          help="按清单全量核对 SHA-256 后还原技能目录")
    p_sr.add_argument("backup_zip", help="备份 zip 路径")
    p_sr.add_argument("--manifest", required=True, help="备份清单 JSON 路径")
    p_sr.add_argument("--target", required=True, help="还原目标目录")

    # --- 5. redline-guard / test-static-check ---
    p_rg = sub.add_parser("redline-guard", parents=[common],
                          help="全局 before_tool_call 阻塞式红线钩子")
    p_rg.add_argument("--event-json", default=None, help="工具调用事件 JSON 路径")
    p_rg.add_argument("--tool", default=None, help="工具名称")
    p_rg.add_argument("--command", dest="tool_command", default=None, help="待检查命令文本")
    p_rg.add_argument("--path", default=None, help="待检查目标路径")
    p_rg.add_argument("--config", default=None, help="hooks.yaml 或 JSON 配置")
    p_rg.add_argument("--audit-log", default=None, help="拦截审计 JSONL 日志路径")
    p_rg.add_argument("--approved", action="append", default=[],
                      help="追加受保护的已批准文件路径")
    p_rg.add_argument("--declared", action="append", default=[],
                      help="追加允许写入的声明文件路径")
    p_rg.add_argument("--allowed-temp-dir", default=None,
                      help="允许写入临时文件的目录（相对 workspace_root），豁免未声明写入限制但仍防逃逸")

    p_tsc = sub.add_parser("test-static-check", parents=[common],
                           help="测试代码静态安全检查（只读）")
    p_tsc.add_argument("paths", nargs="+", help="待扫描测试文件或目录")
    p_tsc.add_argument("-o", "--output", default=None, help="将结果写入指定新文件")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_output(getattr(args, "encoding", "utf-8"))
    try:
        if args.command == "snapshot":
            return fingerprint.run_snapshot(
                args.paths, args.output, args.label, args.exclude,
                args.json, _out, strip_fenced=args.strip_fenced)
        if args.command == "verify":
            return fingerprint.run_verify(
                args.manifest, args.base, args.json, _out)
        if args.command == "junit-tally":
            expects = {"tests": args.expect_tests,
                       "failures": args.expect_failures,
                       "errors": args.expect_errors,
                       "skipped": args.expect_skipped}
            return junit_tally.run_tally(args.paths, expects,
                                         args.json, _out)
        if args.command == "diffstat":
            return diffstat_mod.run_diffstat(
                args.paths, args.base, args.include, args.exclude,
                args.json, _out, _err, declared_path=args.declared,
                java_classes=args.java_classes)
        if args.command == "gate-lint":
            return gate_lint.run_gate_lint(
                args.spec_dir, args.stage, args.rules, args.stage_map,
                args.output, args.json, _out, strip_fenced=args.strip_fenced)
        if args.command == "approve-record":
            return approvals.run_approve_record(
                args.ledger, args.doc, args.approval_id, args.approver,
                args.approved_date, args.code_commit, args.spec_commit,
                args.base, args.strip_fenced, args.json, _out)
        if args.command == "approve-verify":
            return approvals.run_approve_verify(
                args.ledger, args.base, args.code_commit, args.spec_commit,
                args.code_repo, args.spec_repo, args.output, args.json, _out)
        if args.command == "relay":
            if args.relay_cmd == "pack":
                return relay.run_relay_pack(
                    args.outbox, args.output, args.rules, args.card_out,
                    args.meta, args.max_card_lines, args.json, _out,
                    gitleaks_bin=args.gitleaks_bin, gitleaks_config=args.gitleaks_config)
            if args.relay_cmd == "unpack":
                return relay.run_relay_unpack(
                    args.bundle, args.output, args.rules, args.json, _out,
                    gitleaks_bin=args.gitleaks_bin, gitleaks_config=args.gitleaks_config)
        if args.command == "whitelist-check":
            return whitelist.run_whitelist_check(
                args.repo_dir, args.declared, args.base, args.config,
                args.max_files, args.max_lines, args.output, args.json, _out)
        if args.command == "receipt-check":
            return receipt.run_receipt_check(
                args.receipt, args.test_plan, args.code_commit,
                args.output, args.json, _out)
        if args.command == "skill-backup":
            return skill_backup.run_skill_backup(
                args.skill_dir, args.output, args.manifest, args.json, _out)
        if args.command == "skill-restore":
            return skill_backup.run_skill_restore(
                args.backup_zip, args.manifest, args.target, args.json, _out)
        if args.command == "redline-guard":
            return redline_guard.run_redline_guard(
                args.event_json, args.tool, args.tool_command, args.path,
                args.config, args.audit_log, args.approved, args.declared,
                args.json, _out, allowed_temp_dir=args.allowed_temp_dir)
        if args.command == "test-static-check":
            return test_static_check.run_test_static_check(
                args.paths, args.output, args.json, _out)
    except PrecheckError as exc:
        _err("错误：%s" % exc)
        return 2
    except BrokenPipeError:
        return 2
    except Exception as exc:  # 兜底：命令行工具不向用户打印堆栈
        _err("错误：未预期异常：%s" % exc)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
