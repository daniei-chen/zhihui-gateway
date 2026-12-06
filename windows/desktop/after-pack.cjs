const {spawnSync} = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

module.exports = async function afterPack(context) {
  if (context.electronPlatformName !== 'win32') return;

  const executableName = `${context.packager.appInfo.productFilename}.exe`;
  const executablePath = path.join(context.appOutDir, executableName);
  const iconPath = path.resolve(__dirname, '../../web/public/favicon/favicon.ico');
  const resourceEditorSource = path.join(
    __dirname,
    'node_modules',
    'electron-winstaller',
    'vendor',
    'rcedit.exe',
  );
  const version = context.packager.appInfo.version;
  if (!/^\d+\.\d+\.\d+$/.test(version)) {
    throw new Error(`Windows 桌面包版本号无效：${version}`);
  }
  const versionWithBuild = version.includes('.') && version.split('.').length === 3
    ? `${version}.0`
    : version;

  for (const file of [executablePath, iconPath, resourceEditorSource]) {
    if (!fs.existsSync(file)) throw new Error(`Electron 桌面包缺少资源文件：${file}`);
  }

  const tempRoot = path.join(process.env.LOCALAPPDATA || os.tmpdir(), 'Temp');
  await fs.promises.mkdir(tempRoot, {recursive: true});
  const stagingDirectory = await fs.promises.mkdtemp(path.join(tempRoot, 'zhihui-rcedit-'));
  try {
    const stagedExecutable = path.join(stagingDirectory, 'zhihui.exe');
    const stagedIcon = path.join(stagingDirectory, 'zhihui.ico');
    const resourceEditor = path.join(stagingDirectory, 'rcedit.exe');
    await Promise.all([
      fs.promises.copyFile(executablePath, stagedExecutable),
      fs.promises.copyFile(iconPath, stagedIcon),
      fs.promises.copyFile(resourceEditorSource, resourceEditor),
    ]);

    const args = [
      stagedExecutable,
      '--set-icon', stagedIcon,
      '--set-file-version', versionWithBuild,
      '--set-product-version', versionWithBuild,
      '--set-version-string', 'CompanyName', '智汇网关',
      '--set-version-string', 'FileDescription', '智汇网关本地桌面应用',
      '--set-version-string', 'ProductName', '智汇网关',
      '--set-version-string', 'InternalName', '智汇网关',
      '--set-version-string', 'OriginalFilename', executableName,
    ];
    const result = spawnSync(resourceEditor, args, {windowsHide: true, encoding: 'utf8'});
    if (result.error) throw result.error;
    if (result.status !== 0) {
      throw new Error(`写入 Windows 桌面程序图标与版本资源失败：${result.stderr || result.stdout}`);
    }
    await fs.promises.copyFile(stagedExecutable, executablePath);
  } finally {
    await fs.promises.rm(stagingDirectory, {recursive: true, force: true});
  }
};
