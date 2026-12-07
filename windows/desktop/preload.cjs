const {contextBridge, ipcRenderer} = require('electron');

contextBridge.exposeInMainWorld('zhihuiDesktop', {
  isDesktop: true,
  version: () => ipcRenderer.invoke('desktop:version'),
  checkForUpdates: () => ipcRenderer.invoke('desktop:check-updates'),
});
