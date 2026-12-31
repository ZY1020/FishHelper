'use strict';
const byId = id => document.getElementById(id);
const access = { permissions: ['nativeMessaging'] };
const labels = {ready:'已就绪',off:'未启动',starting:'启动中',other:'配置不同',occupied:'端口占用',failed:'启动失败'};
const errors = {
  busy:'另一个窗口正在启动服务，请稍后重新检测。',
  occupied:'已有其他程序或旧版服务占用端口。请先确认并关闭旧服务，再重新检测。',
  launch:'启动未完成。请确认 PostgreSQL 已启动且内存充足，稍后重新检测。',
  invalid:'启动器版本与扩展不匹配，请更新启动器。'
};
const start = byId('start');
const refresh = byId('refresh');
const notice = byId('notice');
byId('extension-id').textContent = chrome.runtime.id;
let busy = false;
function pending(value) {
  busy = start.disabled = refresh.disabled = value;
  start.textContent = value ? '正在检查…' : '一键启动并进入工作台';
}
function manual(message) {
  pending(false);
  notice.textContent = message;
  byId('help').open = true;
}
function connect(action) {
  pending(true);
  byId('help').open = false;
  notice.textContent = '正在检查本机服务…';
  let port;
  let finished = false;
  try {
    port = chrome.runtime.connectNative('com.fishhelper.launcher');
    port.onDisconnect.addListener(() => {
      const error = chrome.runtime.lastError;
      if (!finished) manual(error?.message?.includes('not found')
        ? '未找到本机启动器。请按下方说明完成一次注册。'
        : '未能连接本机启动器。请检查扩展 ID 和启动器注册。');
    });
    port.onMessage.addListener(({state, error, done}) => {
      if (state) for (const key of ['bge','app']) {
        byId(key).dataset.state = state[key];
        byId(key).textContent = labels[state[key]] || '待检查';
      }
      if (!done) {
        start.textContent = state.bge === 'starting' ? '正在加载模型…' : '正在启动工作台…';
        notice.textContent = '请保持此页打开。启动完成后会自动进入工作台。';
        return;
      }
      finished = true;
      port.disconnect();
      pending(false);
      if (error) return manual(errors[error] || '启动失败，请重新检测。');
      if (state.app === 'ready' && state.bge === 'ready') {
        byId('heading').textContent = '工作台已就绪';
        notice.textContent = '模型和工作台都在运行，可以直接进入。';
        start.textContent = '进入工作台';
        if (action === 'start') location.replace('http://127.0.0.1:8765/workbench');
      } else {
        byId('heading').textContent = '启动选品工作台';
        notice.textContent = '只启动尚未运行的服务，完成后自动进入工作台。';
      }
    });
    port.postMessage({action});
  } catch {
    manual('无法连接本机启动器，请检查扩展权限和注册状态。');
  }
}
async function requestAction(action) {
  if (busy) return;
  pending(true);
  notice.textContent = '如 Chrome 显示本机通信提示，请确认后继续。';
  try {
    // Must request from the original click, before any asynchronous status checks.
    if (await chrome.permissions.request(access)) return connect(action);
  } catch { /* Chrome can disallow native messaging. Keep manual access available. */ }
  manual('未获得本机通信权限。你可以重新授权，或手动启动后直接打开工作台。');
}
start.addEventListener('click', () => requestAction('start'));
refresh.addEventListener('click', () => requestAction('status'));
pending(true);
chrome.permissions.contains(access).then(granted => {
  if (granted) return connect('status');
  pending(false);
  notice.textContent = '首次启动需允许扩展与本机程序通信，之后按一次即可启动两项服务。';
}).catch(() => manual('无法检测扩展权限。请在 Chrome 里重新加载 FishHelper。'));
