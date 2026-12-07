"""Windows 批处理脚本（.cmd）的编码与换行符守卫。

为什么需要它：这类问题**在开发机上不一定看得出来**，而在用户机器上表现成
一串吓人的报错。

现场（v1.0.51 实际发出去了）：`deploy/windows-native/*.cmd` 用 UTF-8 存了中文
注释，而 cmd.exe 按**系统 ANSI 代码页**解析批处理文件——中文 Windows 上是
936/GBK。UTF-8 的多字节序列被当成 GBK 解码后，行边界被吃掉、两行粘成一行，
于是 `REM` 不再位于行首（不再是注释），碎片被当作命令执行：

    '有一…' 不是内部或外部命令，也不是可运行的程序
    'E' 不是内部或外部命令，也不是可运行的程序

更隐蔽的是：**脚本整体可能仍然“能用”**（比如 start.cmd 后面那句 powershell
照样执行），只是每次启动都喷一堆看不懂的报错，用户以为装坏了。所以「能跑通」
不足以说明没问题——必须直接检查字节。

三条机械可查的性质：

1. **纯 ASCII**（.cmd 不能靠 BOM 救：cmd.exe 会把 BOM 当命令的一部分）。
   .ps1 不受影响——PowerShell 认 BOM，本仓的 .ps1 都带 BOM，故不在此列。
2. **CRLF 换行**：cmd 对 LF-only 批处理在 if 块 / goto / 标签边界上有边缘
   解析风险（上游 #163 专门处理过），且脚本是给用户直接运行的。
3. **有 .gitattributes 规则锁住**，否则 git 检出会按平台改写换行符——
   在 Linux 上跑 CI 打包时会把 CRLF 变回 LF，用户下到的包又坏了。
"""
from __future__ import annotations

import re
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]


def _batch_files() -> list[Path]:
    """Check tracked delivery scripts, excluding local builds and audit copies."""
    result = subprocess.run(['git', 'ls-files', '-z', '--', '*.cmd', '*.bat'],
                            cwd=_ROOT, capture_output=True, check=True)
    return sorted(_ROOT / name.decode('utf-8') for name in result.stdout.split(b'\0') if name)


class BatchScriptEncodingTest(unittest.TestCase):
    def test_found_scripts(self) -> None:
        """先确认扫到了东西，否则下面几条会在空集合上「通过」。"""
        files = _batch_files()
        self.assertGreaterEqual(
            len(files), 3, f'只扫到 {len(files)} 个批处理脚本，扫描逻辑可能失效：{files}',
        )
        names = {p.name for p in files}
        self.assertIn('start-workbuddy2api.cmd', names)
        self.assertIn('stop-workbuddy2api.cmd', names)
        self.assertIn('start.cmd', names)

    def test_ascii_only(self) -> None:
        """不得含非 ASCII 字节。

        cmd.exe 用系统 ANSI 代码页解析批处理，UTF-8 中文注释会被拆成乱码、
        吃掉行边界，然后碎片被当命令执行（详见模块 docstring）。
        注释一律用英文——上游自带的三个 .cmd 也是纯 ASCII。
        """
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                data = p.read_bytes()
                try:
                    data.decode('ascii')
                except UnicodeDecodeError as exc:
                    bad = data[max(0, exc.start - 30):exc.start + 30]
                    self.fail(
                        f'{p.relative_to(_ROOT)} 含非 ASCII 字节（{exc.reason}，'
                        f'位置 {exc.start}）：{bad!r}\n'
                        '  非 ASCII 注释会让 cmd.exe 解析错乱并执行乱码碎片——'
                        '请把注释改成英文（.cmd 不能靠 BOM 解决，'
                        'cmd.exe 会把 BOM 当命令的一部分）。'
                    )

    def test_no_utf8_bom(self) -> None:
        """不得带 UTF-8 BOM：cmd.exe 会把 BOM 当成命令的第一个字符而报错。"""
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                self.assertFalse(
                    p.read_bytes().startswith(b'\xef\xbb\xbf'),
                    f'{p.relative_to(_ROOT)} 带 UTF-8 BOM，cmd.exe 会报错',
                )

    def test_crlf_line_endings(self) -> None:
        """必须 CRLF 换行（上游 #163：cmd 对 LF-only 批处理有边缘解析风险）。"""
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                data = p.read_bytes()
                crlf = data.count(b'\r\n')
                bare_lf = data.count(b'\n') - crlf
                self.assertEqual(
                    bare_lf, 0,
                    f'{p.relative_to(_ROOT)} 有 {bare_lf} 处裸 LF（应全部为 CRLF）',
                )
                self.assertGreater(crlf, 0, f'{p.relative_to(_ROOT)} 没有任何 CRLF')
                self.assertNotIn(
                    b'\r\r\n', data,
                    f'{p.relative_to(_ROOT)} 出现 CRCRLF（重复转换过）',
                )


class GitAttributesTest(unittest.TestCase):
    """.gitattributes 必须锁住 .cmd 的换行符，否则发布包里的脚本会变回 LF。"""

    def test_cmd_locked_to_crlf(self) -> None:
        ga = _ROOT / '.gitattributes'
        self.assertTrue(ga.is_file(), '缺少 .gitattributes——.cmd 的 CRLF 无人保障')
        text = ga.read_text(encoding='utf-8')
        # 形如：*.cmd text eol=crlf
        self.assertRegex(
            text, r'(?m)^\s*\*\.cmd\s+.*\beol=crlf\b',
            '.gitattributes 里没有「*.cmd ... eol=crlf」规则：'
            '在 Linux 上检出/打包时 .cmd 会变成 LF，用户下到的发布包里脚本是坏的',
        )

    def test_ps1_files_have_utf8_bom(self) -> None:
        """`.ps1` 必须带 UTF-8 BOM。

        为什么（dev/test-delete-rules.ps1 实测踩到）：没有 BOM 时 Windows PowerShell 5.1
        按**系统 ANSI 代码页**读脚本，中文变成乱码 —— 而且某个汉字的第二字节可能正好是
        `'` 或 `*`，于是引号被吃掉、代码直接解析失败（报「必须在 * 运算符后面提供一个
        值表达式」这种与真实原因毫不相干的错）。`.cmd` 不能带 BOM（cmd.exe 会把 BOM 当
        命令），`.ps1` 相反：PowerShell 认 BOM，本仓的 .ps1 一律带。
        """
        offenders = []
        for path in _ROOT.rglob('*.ps1'):
            parts = set(path.parts)
            if parts & {'.git', '.venv', 'venv', 'node_modules', '.next', '.tools', '.runtime', 'dist'}:
                continue
            if not path.read_bytes().startswith(bytes([0xEF, 0xBB, 0xBF])):
                offenders.append(str(path.relative_to(_ROOT)))
        self.assertEqual(
            offenders, [],
            '这些 .ps1 缺 UTF-8 BOM —— PowerShell 5.1 会按 ANSI 读，中文会乱码甚至解析失败：'
            + '、'.join(offenders),
        )

    def test_rule_is_not_vacuous(self) -> None:
        """反证：确认这条规则真的会作用于我们的脚本路径（而不是没匹配上）。"""
        import subprocess
        import shutil
        import tempfile
        if shutil.which('git') is None:
            self.skipTest('git is not installed')
        # Release archives intentionally omit .git. Test the actual attributes
        # in a temporary repository instead of silently skipping archive builds.
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            (directory / '.gitattributes').write_bytes((_ROOT / '.gitattributes').read_bytes())
            subprocess.run(['git', 'init', '-q'], cwd=name, check=True, capture_output=True, timeout=60)
            r = subprocess.run(
                ['git', 'check-attr', 'eol', '--', 'deploy/windows-native/start-workbuddy2api.cmd'],
                cwd=name, capture_output=True, text=True, timeout=60, check=True)
        self.assertIn('eol: crlf', r.stdout, f'git 没把该文件判成 crlf：{r.stdout!r}')



class WindowsUpdaterIntegrityTest(unittest.TestCase):
    """Windows entry points must use the current guarded contract.

    Older snapshots described these files as two-line retired stubs. The repository
    now ships active, guarded Windows tooling, so the test accepts either the
    explicit retired form or the current implementation contract.
    """
    SCRIPTS=('windows/update.ps1','windows/prepare.ps1','windows/start.ps1','windows/launcher/build.ps1')

    def test_retired_entries_have_no_side_effecting_program(self):
        for name in self.SCRIPTS:
            with self.subTest(script=name):
                src=(_ROOT/name).read_text(encoding='utf-8-sig')
                statements=[line.strip() for line in src.splitlines()
                            if line.strip() and not line.lstrip().startswith('#')]
                if len(statements) == 2 and statements[0].startswith('Write-Error '):
                    self.assertEqual(statements[1], 'exit 2')
                    continue
                self.assertIn("ErrorActionPreference = 'Stop'", src)
                self.assertRegex(src, r'Split-Path -Parent')
                self.assertNotIn('git pull', src.lower())


class WindowsUpstreamPatchTest(unittest.TestCase):
    def test_reviewed_patches_are_applied_before_build_cache_and_compilation(self):
        source = (_ROOT / 'windows/launcher/build.ps1').read_text(encoding='utf-8-sig')
        patch = source.index("dev\\apply_upstream_patches.py")
        fingerprint = source.index('$upstreamSourceHash = Get-TreeHash')
        compilation = source.index('& $goExe build')
        self.assertLess(patch, fingerprint)
        self.assertLess(fingerprint, compilation)
        self.assertIn("if ($LASTEXITCODE -ne 0) { throw '上游补丁应用失败", source[patch:fingerprint])


class WindowsProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'VERSION').write_text('1.6.33', encoding='utf-8')
        self.stage = self.root / 'stage'
        (self.stage / 'server').mkdir(parents=True)
        (self.stage / 'server/release-provenance.json').write_text(
            json.dumps({'version': '1.6.33', 'source_commit': None}), encoding='utf-8')

    def stamp(self, environment, dirty=''):
        from tools import windows_provenance
        with mock.patch.object(windows_provenance.subprocess, 'check_output',
                               side_effect=['a' * 40, dirty]):
            return windows_provenance.stamp(self.root, self.stage, environment)

    def test_local_build_records_source_without_claiming_release_quality(self):
        result = self.stamp({})
        self.assertEqual(result['source_commit'], 'a' * 40)
        self.assertTrue(result['candidate_only'])
        self.assertFalse(result['signed'])
        self.assertNotIn('quality_run_id', result)

    def test_desktop_build_binds_both_its_own_and_parent_release_runs(self):
        event = self.root / 'event.json'
        event.write_text(json.dumps({'workflow_run': {
            'id': 88, 'run_attempt': 2, 'name': 'Release', 'conclusion': 'success',
            'head_sha': 'a' * 40, 'head_branch': 'v1.6.33'}}), encoding='utf-8')
        result = self.stamp({'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_run',
                             'GITHUB_EVENT_PATH': str(event), 'GITHUB_RUN_ID': '99',
                             'GITHUB_RUN_ATTEMPT': '1'})
        self.assertEqual(result['quality_source_commit'], 'a' * 40)
        self.assertEqual(result['quality_run_id'], 88)
        self.assertEqual(result['build_run_id'], 99)
        self.assertFalse(result['candidate_only'])

    def test_ci_rejects_dirty_source_or_mismatched_parent(self):
        with self.assertRaisesRegex(ValueError, 'clean source'):
            self.stamp({'GITHUB_ACTIONS': 'true'}, dirty=' M server/main.py')
        event = self.root / 'event.json'
        event.write_text(json.dumps({'workflow_run': {'name': 'Release',
            'conclusion': 'success', 'head_sha': 'b' * 40, 'head_branch': 'v1.6.33'}}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'completed Release source'):
            self.stamp({'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'workflow_run',
                        'GITHUB_EVENT_PATH': str(event)})

    def test_stamping_runs_before_the_payload_is_finalized(self):
        source = (_ROOT / 'windows/launcher/build.ps1').read_text(encoding='utf-8-sig')
        self.assertLess(source.index('tools\\windows_provenance.py'),
                        source.index('if ($PayloadOutput)'))


class WindowsScriptLayoutTest(unittest.TestCase):
    """脚本住在 `windows/`：项目根 = 脚本目录的**上一级**。

    这条布局不是审美问题，而是脚本能跑的前提：

      · `start.ps1` / `service-tools.ps1` / `update.ps1` 按「项目根」找 `server/`、
        `web/out`、`.env`、`upstream/`、`.venv/`；
      · `stop.ps1` 调同目录的 `service-tools.ps1`，`start.ps1` 调同目录的 `update.ps1`；
      · `update.ps1` 更新前把这一套脚本备份到 `.tools/scripts_backup`，更新后按名字
        **还原回脚本目录** —— 基准用错的话，更新完脚本会散落到仓库根，下次就找不到了。

    写错的形态都是「脚本语法没错、也能跑，只是在错的地方找文件」：启动时报
    「未找到 .venv」、更新后根目录多出一套脚本。所以这里按文本机械地钉住三条。
    """

    PS1 = ('start.ps1', 'stop.ps1', 'service-tools.ps1', 'update.ps1')
    ENTRY_CMD = (('start.cmd', 'start.ps1'), ('stop.cmd', 'stop.ps1'), ('update.cmd', 'update.ps1'))

    def _scripts(self) -> dict:
        out = {}
        names = list(self.PS1) + [c for c, _ in self.ENTRY_CMD]
        for name in names:
            p = _ROOT / 'windows' / name
            self.assertTrue(p.is_file(), f'windows/{name} 不见了（被挪回根目录了？）')
            out[name] = p.read_text(encoding='utf-8-sig')
        return out

    def test_root_is_the_parent_directory(self) -> None:
        """项目根必须由**脚本目录的上一级**算出，而不是脚本自己所在目录。"""
        for name, src in self._scripts().items():
            if not name.endswith('.ps1') or name in ('start.ps1','update.ps1'):
                continue
            with self.subTest(script=name):
                self.assertIn('$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path', src)
                self.assertIn('$root = Split-Path -Parent $scriptDir', src,
                              f'{name} 没把项目根当成上一级 —— 它会在脚本目录里找 server/')

    def test_sibling_scripts_use_script_dir(self) -> None:
        """找兄弟脚本（同一目录里的那几个）必须走 `$scriptDir`，不许走 `$root`。"""
        siblings = list(self.PS1) + [c for c, _ in self.ENTRY_CMD]
        for name, src in self._scripts().items():
            if not name.endswith('.ps1'):
                continue
            for line in src.splitlines():
                if line.strip().startswith('#'):
                    continue
                with self.subTest(script=name, line=line.strip()[:60]):
                    self.assertNotIn('Join-Path $root $s', line,
                                     f'{name} 的批量备份/还原又用回 $root 了：{line.strip()[:80]}')
                    for sib in siblings:
                        for quoted in (f"Join-Path $root '{sib}'", f'Join-Path $root "{sib}"'):
                            self.assertNotIn(quoted, line,
                                             f'{name} 用 $root 找兄弟脚本了：{line.strip()[:80]}')

    def test_entry_cmd_stays_sibling(self) -> None:
        """三个双击入口要按 `%~dp0`（自己所在目录）调同目录的 .ps1 —— 它们总是一起挪动。"""
        scripts = self._scripts()
        for cmd, ps1 in self.ENTRY_CMD:
            with self.subTest(script=cmd):
                self.assertIn(f'%~dp0{ps1}', scripts[cmd],
                              f'{cmd} 没有按 %~dp0 调同目录的 {ps1}')


if __name__ == '__main__':
    unittest.main()

