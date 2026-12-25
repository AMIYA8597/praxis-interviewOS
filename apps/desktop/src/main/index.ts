import { app, BrowserWindow, dialog, ipcMain, Menu, globalShortcut, desktopCapturer } from 'electron';
import * as path from 'path';
import isDev from 'electron-is-dev';
import { getAudioSources, setupAudioCapture } from './audio';
import { deleteCredential, getCredential, saveCredential } from './storage';
import { setupScreenshotCapture, cleanupScreenshotCapture } from './capture';

let mainWindow: BrowserWindow | null = null;
let isSessionActive = false; // Mock for now

const createWindow = () => {
  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    webPreferences: {
      preload: path.join(__dirname, '../preload/index.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true
    }
  });
  
  const startUrl = isDev
    ? 'http://localhost:5173'  // Vite dev server
    : `file://${path.join(__dirname, '../renderer/index.html')}`;
  
  mainWindow.loadURL(startUrl);
  if (isDev) mainWindow.webContents.openDevTools();

  mainWindow.on('close', (event) => {
    if (!isSessionActive || !mainWindow) return;
    // Nothing in the renderer listens for 'app.confirmQuit', so the old handler left the window
    // impossible to close during a session. Ask here, in the main process, instead.
    event.preventDefault();
    const win = mainWindow;
    dialog
      .showMessageBox(win, {
        type: 'question',
        buttons: ['Leave', 'Stay'],
        defaultId: 1,
        cancelId: 1,
        message: 'An interview session is still active.',
        detail: 'Leaving now ends the session on this device.',
      })
      .then(({ response }) => {
        if (response === 0) {
          isSessionActive = false;
          win.close();
        }
      })
      .catch((err) => console.error('Close confirmation failed:', err));
  });

  // Drop the reference once the window is gone so 'activate' (macOS) can recreate it.
  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  setupScreenshotCapture(mainWindow);
  setupAudioCapture();
};

app.whenReady().then(() => {
  createWindow();

  const menu = Menu.buildFromTemplate([
    {
      label: 'File',
      submenu: [
        { label: 'Exit', accelerator: 'CmdOrCtrl+Q', click: () => app.quit() }
      ]
    },
    ...(isDev ? [{
      label: 'Dev',
      submenu: [
        { role: 'toggleDevTools' as const }
      ]
    }] : [])
  ]);
  
  Menu.setApplicationMenu(menu);

  app.on('activate', () => {
    if (mainWindow === null) createWindow();
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});

app.on('will-quit', () => {
  globalShortcut.unregisterAll();
  cleanupScreenshotCapture();
});

// IPC Handlers
ipcMain.handle('system.getStatus', () => {
  return {
    os: process.platform,
    electron: process.versions.electron,
    node: process.versions.node
  };
});

let activeAudioSourceId: string | null = null;
const registeredShortcuts = new Map<string, string>();

ipcMain.handle('audio.getSources', async () => {
  return await getAudioSources();
});

ipcMain.handle('audio.startCapture', (_event, sourceId: string) => {
  activeAudioSourceId = sourceId;
  mainWindow?.webContents.send('audio.captureStarted', sourceId);
  return { success: true, sourceId };
});

ipcMain.handle('audio.stopCapture', () => {
  activeAudioSourceId = null;
  mainWindow?.webContents.send('audio.captureStopped');
  return { success: true };
});

ipcMain.handle('screen.getSources', async () => {
  try {
    const sources = await desktopCapturer.getSources({ types: ['screen', 'window'] });
    return sources.map(s => ({ id: s.id, name: s.name }));
  } catch (e) {
    return [];
  }
});

ipcMain.handle('screen.captureNow', async () => {
  // Explicitly trigger a capture without global shortcut
  try {
    const sources = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 1920, height: 1080 } });
    if (sources.length > 0) {
      const dataUrl = sources[0].thumbnail.toDataURL();
      mainWindow?.webContents.send('screenshot.captureReady', dataUrl);
    }
  } catch (e) {
    console.error("Manual capture failed:", e);
  }
});

ipcMain.handle('shortcut.register', (_event, name: string, accelerator: string) => {
  if (registeredShortcuts.has(name)) {
    globalShortcut.unregister(registeredShortcuts.get(name)!);
  }
  registeredShortcuts.set(name, accelerator);
  return globalShortcut.register(accelerator, () => {
    mainWindow?.webContents.send(`shortcut.${name}`);
  });
});

ipcMain.handle('shortcut.unregister', (_event, name: string) => {
  const accelerator = registeredShortcuts.get(name);
  if (accelerator) {
    globalShortcut.unregister(accelerator);
    registeredShortcuts.delete(name);
    return true;
  }
  return false;
});

ipcMain.handle('storage.set', (_event, key: string, value: string) => {
  saveCredential(key, value);
});

ipcMain.handle('storage.get', (_event, key: string) => {
  return getCredential(key);
});

ipcMain.handle('storage.delete', (_event, key: string) => {
  // Remove the entry; writing an encrypted empty string left the key behind.
  deleteCredential(key);
});

ipcMain.handle('auth.logout', (_event) => {
  deleteCredential('auth-token');
  mainWindow?.webContents.send('auth.updated', '');
});

// Keep backward compatible session handling temporarily if renderer still uses it?
// Actually phase 4.3 handles fixing the renderer.
ipcMain.handle('session.start', (_event, sessionId: string) => {
  isSessionActive = true;
  mainWindow?.webContents.send('session.started', sessionId);
});

ipcMain.handle('session.stop', () => {
  isSessionActive = false;
});
