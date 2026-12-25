const preview = document.querySelector(".preview");
const tasks = document.querySelector("#tasks");
const watching = document.querySelector("#watching");
const tabs = document.querySelector("#tabs");
const stage = document.querySelector("#stage");
const summary = document.querySelector("#summary");
const size = document.querySelector("#size");
const labels = { starting: "启动中", running: "进行中", done: "已完成", error: "失败" };
let jobs = [];
let watchedId;
let layoutKey;
const terminals = new Map();

function make(tag, className, text) {
  const element = document.createElement(tag);
  element.className = className;
  if (text) element.textContent = text;
  return element;
}

function title(job) {
  return job.task.replace(/\s+/g, " ").trim();
}

function watch(id) {
  watchedId = id;
  window.pixelTasks.windowAction(id ? "expand" : "collapse");
  render();
}

function makeTerminal(job, compact) {
  const frame = make("div", "terminal");
  const output = make("pre", "");
  output.tabIndex = 0;
  output.setAttribute("aria-label", "任务终端输出");
  const status = make("output", "status");
  frame.append(output, status);
  terminals.set(job.id, { output, status, compact });
  if (compact) {
    const zoom = make("button", "zoom", "⤢");
    zoom.title = "放大预览";
    zoom.setAttribute("aria-label", `放大预览 ${title(job)}`);
    zoom.addEventListener("click", () => watch(job.id));
    frame.append(zoom);
  }
  return frame;
}

function rebuild(watched) {
  terminals.clear();
  preview.dataset.view = watched ? "large" : "corner";
  watching.hidden = !watched;
  tasks.hidden = Boolean(watched);
  tasks.replaceChildren();
  tabs.replaceChildren();
  stage.replaceChildren();
  size.hidden = jobs.length === 0;
  size.textContent = watched ? "↙" : "⤢";
  size.title = watched ? "返回小窗" : "放大预览";
  size.setAttribute("aria-label", size.title);
  if (watched) {
    for (const job of jobs) {
      const tab = make("button", "", title(job));
      tab.title = title(job);
      tab.setAttribute("aria-pressed", String(job.id === watched.id));
      tab.addEventListener("click", () => watch(job.id));
      tabs.append(tab);
    }
    stage.append(makeTerminal(watched, false));
  } else if (jobs.length) {
    for (const job of jobs) {
      const card = make("article", "task");
      const name = make("p", "title", title(job));
      name.title = title(job);
      card.append(name, makeTerminal(job, true));
      tasks.append(card);
    }
  } else {
    tasks.append(make("p", "empty", "暂无任务"));
  }
}

function render() {
  const watched = jobs.find(({ id }) => id === watchedId);
  const nextKey = JSON.stringify([watched?.id, jobs.map(({ id }) => id)]);
  if (layoutKey !== nextKey) {
    rebuild(watched);
    layoutKey = nextKey;
  }
  const active = jobs.filter(({ status }) => status === "starting" || status === "running").length;
  summary.textContent = active ? `Terminal · ${active} 项进行中` : "Terminal";
  for (const job of jobs) {
    const view = terminals.get(job.id);
    if (!view) continue;
    const { output, status, compact } = view;
    status.dataset.state = job.status;
    status.textContent = labels[job.status] ?? "";
    const text = job.output.trimEnd() || job.result || (job.status === "done" ? "结果已回填到聊天" : "等待终端输出…");
    if (output.textContent !== text) {
      const follow = !output.textContent || output.scrollHeight - output.scrollTop - output.clientHeight < 24;
      output.textContent = text;
      if (follow || compact) output.scrollTop = output.scrollHeight;
    }
  }
}

function update(next) {
  jobs = next;
  render();
}

size.addEventListener("click", () => watch(watchedId ? undefined : jobs[0]?.id));
document.querySelector("#close").addEventListener("click", () => window.pixelTasks.windowAction("close"));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && watchedId) watch(undefined);
});
window.pixelTasks.onUpdate(update);
window.pixelTasks.list().then(update);