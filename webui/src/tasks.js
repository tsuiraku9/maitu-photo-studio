(() => {
  "use strict";
  const U = window.PhotoUI;
  const { $, element, button } = U;
  const tokenLabels = {
    input_tokens: "输入 Token",
    output_tokens: "输出 Token",
    total_tokens: "总 Token",
    cached_input_tokens: "缓存命中 Token",
    uncached_input_tokens: "缓存未命中 Token",
    input_text_tokens: "输入文字 Token",
    input_image_tokens: "输入图片 Token",
    output_text_tokens: "输出文字 Token",
    output_image_tokens: "输出图片 Token",
  };
  let filters = { status: "", origin: "", kind: "", task_id: "", offset: 0, limit: 12 };
  let galleryFilters = {};
  let items = [];
  let total = 0;
  let task = null;
  let traceTaskId = "";
  let traceSignature = "";
  let generation = 0;
  let detailGeneration = 0;
  let loading = false;
  let pollingTimer = null;
  let pollFailures = 0;
  let disposed = false;

  function taskId(value) {
    const id = value.task_id || value.id;
    if (typeof id !== "string" || !id) throw new Error("任务缺少有效任务号。");
    return id;
  }
  function taskLabel(value) { return U.operations[value.operation] || U.operations[value.kind] || "其它处理任务"; }
  function originLabel(value) { return U.origins[value.origin] || "其它来源（只读）"; }
  function canMutate(value, operation) {
    return value.origin === "webui" && (operation === "cancel" ? value.can_cancel === true : value.can_retry === true);
  }
  function updatePagination() {
    $("previous-task-page").disabled = loading || U.busy || filters.offset === 0;
    $("next-task-page").disabled = loading || U.busy || filters.offset + filters.limit >= total;
    $("refresh-tasks").disabled = loading || U.busy;
  }
  function updateDetailControls() {
    U.unavailable($("task-cancel"), !task || !canMutate(task, "cancel"));
    U.unavailable($("task-retry"), !task || !canMutate(task, "retry"));
    U.unavailable($("task-view-asset"), !task || !task.asset_id);
    $("task-load-preview").disabled = !task?.result_available || U.busy;
    $("task-copy-id").disabled = !task || U.busy;
    $("task-close").disabled = U.busy;
    $("task-refresh-detail").disabled = loading || U.busy;
  }
  function renderTasks() {
    const list = $("task-list");
    list.replaceChildren();
    $("task-empty").hidden = items.length !== 0;
    $("task-table-wrap").hidden = items.length === 0;
    for (const entry of items) {
      const row = element("tr");
      const identity = element("td");
      identity.append(element("p", { class: "mono", title: taskId(entry) }, taskId(entry).slice(0, 12)), element("p", { class: "help" }, originLabel(entry)));
      const operation = element("td", {}, taskLabel(entry));
      const state = element("td");
      state.append(element("span", { class: `badge status-${entry.status}` }, entry.backfill_skipped ? "已跳过" : U.taskStatuses[entry.status] || "未知状态"), element("p", { class: "help" }, entry.paid_request_started ? "模型请求已开始，可能已计费" : "尚未标记模型请求开始"));
      if (entry.delivery_status === "sent") state.append(element("p", { class: "help" }, "照片已发送"));
      if (entry.error) state.append(element("p", { class: "task-error" }, String(entry.error)));
      const assetCell = element("td");
      if (entry.asset_id) assetCell.append(element("p", { class: "mono" }, `素材：${entry.asset_id}`));
      if (entry.asset_status) assetCell.append(element("p", { class: "help" }, `素材状态：${U.assetStatuses[entry.asset_status] || "未知状态"}`));
      if (entry.batch_id) assetCell.append(element("p", { class: "mono" }, `批次：${entry.batch_id}`));
      if (entry.parent_task_id) assetCell.append(element("p", { class: "mono" }, `父任务：${entry.parent_task_id.slice(0, 12)}`));
      if (entry.output_image?.size_kb !== undefined) assetCell.append(element("p", { class: "help" }, `发送图 ${Number(entry.output_image.size_kb).toFixed(2)} KB`));
      if (!entry.asset_id && !entry.batch_id) assetCell.append(element("span", { class: "help" }, entry.result_available ? "生成结果可查看" : entry.result_cleaned ? "结果已清理" : "暂无结果"));
      const created = element("td", {}, U.formatTime(entry.created_at));
      const actions = element("td");
      const toolbar = element("div", { class: "toolbar" });
      toolbar.append(button("详情与过程", () => openTask(taskId(entry)), { disabled: U.busy }));
      if (entry.origin === "webui") {
        const cancel = button("取消", () => mutateTask("cancel", entry), { "data-mutate": "", class: "danger" });
        const retry = button("重试", () => mutateTask("retry", entry), { "data-mutate": "" });
        U.unavailable(cancel, !canMutate(entry, "cancel"));
        U.unavailable(retry, !canMutate(entry, "retry"));
        toolbar.append(cancel, retry);
      }
      actions.append(toolbar);
      row.append(identity, operation, state, assetCell, created, actions);
      [identity, operation, state, assetCell, created, actions].forEach((cell, index) => cell.setAttribute("data-label", ["任务与来源", "处理方式", "状态", "结果与关联", "创建时间", "操作"][index]));
      list.append(row);
    }
    $("task-page-label").textContent = total ? `第 ${Math.floor(filters.offset / filters.limit) + 1} 页 · 共 ${total} 条任务` : "共 0 条任务";
    $("task-total").textContent = String(total);
    updatePagination();
  }
  function appendMetadata(list, label, value) {
    const detail = element("dd");
    detail.append(value);
    list.append(element("dt", {}, label), detail);
  }
  function metadata(label, value) {
    appendMetadata($("task-metadata"), label, value);
  }
  function renderUsage(usage) {
    const note = $("task-usage-note");
    const list = $("task-usage-tokens");
    const models = $("task-usage-models");
    list.replaceChildren();
    models.replaceChildren();
    if (!usage?.calls) {
      note.textContent = "此任务暂无模型用量记录。";
      return;
    }
    note.textContent = usageSummary(usage, "共");
    renderUsageTokens(list, usage);
    for (const group of usage.by_model) {
      const panel = element("div", { class: "model-usage-group" });
      const name = group.models.join("、") || "模型未返回";
      const breakdown = element("dl", { class: "metadata" });
      renderUsageTokens(breakdown, group);
      panel.append(element("h4", {}, group.models.length > 1 ? `${name}（批次合计）` : name));
      panel.append(element("p", { class: "help" }, usageSummary(group, "参与")), breakdown);
      models.append(panel);
    }
  }
  function usageSummary(usage, prefix) {
    const parts = [`${prefix} ${usage.calls} 次调用`];
    parts.push(usage.calls_with_tokens ? `${usage.calls_with_tokens} 次提供 Token 用量` : "Token 用量未提供");
    if (usage.embedding_texts) parts.push(`${usage.embedding_texts} 条嵌入输入`);
    return parts.join(" · ");
  }
  function renderUsageTokens(list, usage) {
    if (!usage.calls_with_tokens) return;
    for (const [field, label] of Object.entries(tokenLabels)) {
      const metric = usage.tokens[field];
      if (!metric && !["input_tokens", "output_tokens", "total_tokens"].includes(field)) continue;
      const value = metric ? `${metric.count.toLocaleString("zh-CN")} · ${metric.calls} 次调用` : "未提供";
      appendMetadata(list, label, value);
    }
  }
  function modelUsageDetails(usage) {
    const list = element("dl", { class: "metadata" });
    appendMetadata(list, "模型", usage.models.join("、") || "未返回");
    if (usage.input_texts !== undefined) appendMetadata(list, "嵌入输入", `${usage.input_texts} 条`);
    if (usage.embedding_inputs_by_model?.length > 1) {
      const inputs = usage.embedding_inputs_by_model.map(({ model, input_texts }) => `${model || "模型未返回"} · ${input_texts} 条`);
      appendMetadata(list, "各模型输入", inputs.join("\n"));
    }
    for (const [field, label] of Object.entries(tokenLabels)) {
      if (Object.hasOwn(usage.tokens, field)) appendMetadata(list, label, usage.tokens[field].toLocaleString("zh-CN"));
    }
    if (!Object.keys(usage.tokens).length) appendMetadata(list, "Token 用量", "未提供");
    return list;
  }
  function renderDetail() {
    if (!task) return;
    $("task-metadata").replaceChildren();
    metadata("任务号", taskId(task));
    metadata("处理方式", taskLabel(task));
    metadata("来源", originLabel(task));
    metadata("任务状态", task.backfill_skipped ? "已跳过" : U.taskStatuses[task.status] || "未知状态");
    metadata("图片投递", ({ sent: "已发送", failed: "发送失败", pending: "等待发送", awaiting_receipt: "回执待确认", none: "结果保存在图库" })[task.delivery_status] || "暂无记录");
    metadata("模型请求", task.paid_request_started ? "已开始" : "未开始");
    metadata("素材号", task.asset_id || "暂无");
    metadata("素材状态", task.asset_status ? U.assetStatuses[task.asset_status] || "未知状态" : "暂无");
    metadata("批次号", task.batch_id || "不是批量任务");
    if (task.parent_task_id) {
      const openSource = button(task.parent_task_id, () => openTask(task.parent_task_id), { class: "mono" });
      metadata(task.kind === "photo" ? "来源成片" : "来源任务", openSource);
    }
    if (task.backfill_task_ids?.length) {
      const links = element("div", { class: "row" });
      for (const id of task.backfill_task_ids) links.append(button(id, () => openTask(id), { class: "mono" }));
      metadata("补库任务", links);
    }
    if (Array.isArray(task.image_attachments)) {
      const sources = { gallery: "图库", chat: "聊天", tool: "工具结果", history: "当天成片", queued_source: "来源成片" };
      const entries = task.image_attachments.map((entry) => {
        const roles = entry.roles.map((role) => U.categories[role] || role).join("、");
        return [`图 ${entry.number}`, sources[entry.source], entry.label, roles, entry.usage].filter(Boolean).join(" · ");
      });
      metadata("使用参考图", entries.join("\n") || "未使用参考图");
    } else {
      if (Array.isArray(task.references)) metadata("使用参考图", task.references.filter((entry) => entry.asset_id).map((entry) => `${U.categories[entry.role] || entry.role}：${entry.asset_id}${entry.usage ? ` · ${entry.usage}` : ""}`).join("\n") || "未使用参考图");
      if (task.source_use) metadata("成片参考用途", task.source_use);
    }
    if (task.planning_completed) metadata("视觉策划", "已完成");
    if (task.output_image?.original_kb !== undefined) {
      metadata("图片大小", `${Number(task.output_image.original_kb).toFixed(2)} KB → ${Number(task.output_image.size_kb).toFixed(2)} KB`);
      metadata("发送压缩", task.output_image.enabled ? task.output_image.compressed ? "已压缩" : "未超限，原样发送" : "沿用原图（历史策略）");
      if (task.output_image.width) metadata("发送图尺寸", `${task.output_image.width} × ${task.output_image.height}`);
    }
    metadata("生成结果", task.result_available ? "可查看" : task.result_cleaned ? "结果已清理，保留任务记录" : "暂无可用结果");
    metadata("创建时间", U.formatTime(task.created_at));
    if (task.updated_at) metadata("更新时间", U.formatTime(task.updated_at));
    $("task-detail-error").hidden = !task.error;
    $("task-detail-error").textContent = task.error ? String(task.error) : "";
    $("task-paid-note").hidden = !task.paid_request_started;
    updateDetailControls();
  }
  async function readStepSection(id, stepId, section, panel) {
    let offset = 0;
    const chunks = [];
    while (offset !== null) {
      const result = await U.query("tasks", "step", { task_id: id, step_id: stepId, section, offset });
      if (!panel.isConnected || !task || taskId(task) !== id) return null;
      chunks.push(result.content);
      offset = result.next_offset;
    }
    return JSON.parse(chunks.join(""));
  }
  function renderStepFields(container, fields) {
    for (const [label, value] of Object.entries(fields)) {
      if (value === null || value === undefined) continue;
      const entry = element("div", { class: "trace-field" });
      entry.append(element("strong", {}, label === "model_usage" ? "模型用量" : label));
      if (label === "model_usage") {
        entry.append(modelUsageDetails(value));
      } else if (Array.isArray(value) && value.length && value.every((item) => item?.role && item.content !== undefined)) {
        for (const message of value) {
          entry.append(element("p", { class: "help" }, ({ system: "系统", user: "输入", assistant: "模型" })[message.role] || message.role));
          entry.append(element("pre", {}, Array.isArray(message.content) ? message.content.join("\n\n") : message.content));
        }
      } else if (label === "请求参数" && U.plainObject(value)) {
        renderStepFields(entry, value);
      } else {
        entry.append(element("pre", {}, typeof value === "string" ? value : JSON.stringify(value, null, 2)));
      }
      container.append(entry);
    }
  }
  function renderSteps(id, steps) {
    const signature = JSON.stringify(steps);
    if (id === traceTaskId && signature === traceSignature) return;
    const list = $("task-steps");
    const opened = id === traceTaskId ? new Set([...list.querySelectorAll("details[open]")].map((node) => node.dataset.step)) : new Set();
    traceTaskId = id;
    traceSignature = signature;
    list.replaceChildren();
    $("task-steps-empty").hidden = steps.length > 0;
    for (const step of steps) {
      const item = element("li");
      const details = element("details", { class: "trace-step", "data-step": String(step.id) });
      const summary = element("summary");
      const state = ({ running: "进行中", completed: "已完成", failed: "失败", interrupted: "已中断" })[step.status];
      summary.append(element("span", { class: "trace-title" }, step.title));
      summary.append(element("span", { class: `badge status-${step.status}` }, state));
      summary.append(element("time", { class: "help", datetime: step.started_at }, U.formatTime(step.started_at)));
      const panel = element("div", { class: "trace-content" });
      details.append(summary, panel);
      item.append(details);
      list.append(item);
      let loadingStep = false;
      let loaded = false;
      details.addEventListener("toggle", async () => {
        if (!details.open || loadingStep || loaded) return;
        loadingStep = true;
        panel.textContent = "正在读取步骤…";
        try {
          const [input, output] = await Promise.all([
            readStepSection(id, step.id, "input", panel),
            readStepSection(id, step.id, "output", panel),
          ]);
          if (!input || !output) return;
          panel.replaceChildren();
          for (const [heading, fields] of [["输入", input], ["输出", output]]) {
            if (Object.keys(fields).length === 0) continue;
            panel.append(element("h4", {}, heading));
            renderStepFields(panel, fields);
          }
          if (!panel.childNodes.length) panel.textContent = "此步骤记录了执行时间与状态。";
          loaded = true;
        } catch (error) {
          panel.textContent = U.message(error);
        } finally {
          loadingStep = false;
        }
      });
      details.open = opened.has(String(step.id));
    }
  }
  async function readDetail(id) {
    const current = ++detailGeneration;
    const result = await U.query("tasks", "detail", { task_id: id });
    if (current !== detailGeneration || disposed) return null;
    if (!U.plainObject(result.task) || taskId(result.task) !== id) throw new Error("任务详情响应与查询不一致。");
    task = result.task;
    renderDetail();
    renderUsage(result.model_usage);
    renderSteps(id, Array.isArray(result.steps) ? result.steps : []);
    return task;
  }
  async function openTask(id) {
    if (U.busy) return;
    $("task-result-image").hidden = true;
    $("task-preview-note").textContent = "点击加载成片预览。";
    try { if (await readDetail(id) && !$("task-dialog").open) $("task-dialog").showModal(); }
    catch (error) { U.notify(U.message(error), true); }
  }
  function closeTask() {
    if (U.busy) return;
    detailGeneration += 1;
    task = null;
    traceTaskId = "";
    $("task-steps").replaceChildren();
    $("task-dialog").close();
  }
  async function loadPreview() {
    if (!task?.result_available || U.busy) return;
    const id = taskId(task);
    await U.runExclusive(async () => {
      let preview = await U.query("tasks", "image", { task_id: id });
      if (!preview.ready && preview.available) {
        await U.action("prepare_task_preview", { task_id: id }, U.requestId(), undefined, { tracked: false });
        preview = await U.query("tasks", "image", { task_id: id });
      }
      if (!task || taskId(task) !== id) return;
      if (!preview.ready) { $("task-preview-note").textContent = "结果不可用或已清理，请刷新详情。"; return; }
      U.setImage($("task-result-image"), preview.data_url);
      $("task-result-image").hidden = false;
      $("task-preview-note").textContent = "此处为预览副本，原图按结果保留策略保存。";
    }, "正在准备结果预览…");
  }
  async function copyTaskId() {
    if (!task) return;
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(taskId(task));
      else {
        const field = element("textarea");
        field.value = taskId(task);
        field.setAttribute("aria-label", "待复制任务号");
        $("task-dialog").append(field);
        try {
          field.select();
          if (!document.execCommand("copy")) throw new Error("复制不可用");
        } finally { field.remove(); }
      }
      U.notify("任务号已复制。");
    } catch (_) { U.notify("请在详情中选中完整任务号复制。"); }
  }
  function schedulePoll() {
    if (pollingTimer !== null) clearTimeout(pollingTimer);
    pollingTimer = null;
    if (disposed || U.activeView !== "tasks" || !$("task-poll").checked) { $("poll-status").textContent = "自动刷新已关闭。"; return; }
    if (document.visibilityState === "hidden") { $("poll-status").textContent = "页面已隐藏，轮询暂停。"; return; }
    const interval = Math.min(60000, 5000 * (2 ** pollFailures));
    $("poll-status").textContent = pollFailures ? `查询失败后退避，约 ${interval / 1000} 秒后再查。` : "页面可见时每 5 秒只读刷新。";
    pollingTimer = setTimeout(() => {
      pollingTimer = null;
      if (disposed || U.activeView !== "tasks" || document.visibilityState === "hidden" || !$("task-poll").checked) return;
      if (U.busy || loading) { schedulePoll(); return; }
      void refreshTasks(true);
    }, interval);
  }
  async function refreshTasks(poll = false) {
    if (disposed || U.activeView !== "tasks" || document.visibilityState === "hidden") { schedulePoll(); return; }
    if (loading) return;
    const current = ++generation;
    loading = true;
    $("task-list").setAttribute("aria-busy", "true");
    updatePagination();
    try {
      // 失败的查询可指数退避；轮询不重试 action，也不创建新任务。
      const result = await U.query("tasks", "list", U.clone(filters), { retries: poll ? 0 : 2 });
      if (current !== generation || disposed) return;
      if (!Array.isArray(result.items) || !Number.isInteger(result.total) || result.total < 0) throw new Error("任务列表结构不符合约定。");
      result.items.forEach(taskId);
      items = result.items;
      total = result.total;
      if (!items.length && filters.offset >= total && filters.offset > 0) {
        filters.offset = Math.max(0, Math.floor(Math.max(0, total - 1) / filters.limit) * filters.limit);
        loading = false;
        return refreshTasks(poll);
      }
      renderTasks();
      if (task && $("task-dialog").open) await readDetail(taskId(task));
      pollFailures = 0;
    } catch (error) {
      if (current === generation) {
        pollFailures = Math.min(4, pollFailures + 1);
        $("task-page-label").textContent = "查询失败，请刷新重试";
        if (!poll || pollFailures === 1) U.notify(U.message(error), true);
      }
    } finally {
      if (current === generation) { loading = false; $("task-list").setAttribute("aria-busy", "false"); updatePagination(); }
      schedulePoll();
    }
  }
  async function mutateTask(operation, snapshot) {
    await U.runExclusive(async () => {
      U.requireResolved();
      const id = taskId(snapshot);
      // 不信任旧列表按钮；在发起写操作之前重新核对来源和能力。
      const result = await U.query("tasks", "detail", { task_id: id });
      if (!U.plainObject(result.task) || taskId(result.task) !== id || !canMutate(result.task, operation)) throw new Error("任务来源或状态已经改变，此任务目前不可执行该操作。请刷新列表。");
      const params = { task_id: id };
      const request = U.requestId();
      let token;
      if (operation === "retry") {
        token = await U.confirmAction("retry", params, request, { title: "二次确认：重试任务与模型费用", description: "重试可能再次调用视觉模型或图像生成模型并计费。原任务已经发生的费用不会退回；本页面不会自动重试。", approve: "确认费用并重试" });
        if (!token) return;
      } else {
        const accepted = await U.ask({ title: "取消网页任务", description: "只会取消允许取消的后续处理。模型请求如果已经开始，费用不会退回；不能保证中止已经在执行的模型调用。", summary: `任务号：${id}`, approve: "确认取消任务", danger: true });
        if (!accepted) return;
      }
      const mutation = await U.action(operation, params, request, token);
      U.notify(operation === "cancel" ? "已提交取消请求，请以刷新后的任务状态为准。" : `重试请求已受理${mutation.task_id ? `，任务号：${mutation.task_id}` : ""}。`);
      await refreshTasks(false);
    }, operation === "cancel" ? "正在确认取消任务…" : "正在确认重试费用…");
    schedulePoll();
  }
  function applyFilters() {
    if (U.busy || loading) return;
    filters = { status: $("task-status-filter").value, origin: $("task-origin-filter").value, kind: $("task-kind-filter").value, task_id: $("task-id-filter").value.trim(), offset: 0, limit: Number($("task-page-size").value) };
    const after = $("task-after-filter").value;
    const before = $("task-before-filter").value;
    if (after) filters.created_after = new Date(`${after}T00:00:00`).toISOString();
    if (before) { const end = new Date(`${before}T00:00:00`); end.setDate(end.getDate() + 1); filters.created_before = end.toISOString(); }
    void refreshTasks(false);
  }
  function bind() {
    $("nav-gallery").addEventListener("click", () => U.navigate("gallery", { gallery_filters: galleryFilters }));
    $("apply-task-filters").addEventListener("click", applyFilters);
    $("refresh-tasks").addEventListener("click", () => { if (!U.busy) void refreshTasks(false); });
    $("previous-task-page").addEventListener("click", () => { if (U.busy || loading) return; filters.offset = Math.max(0, filters.offset - filters.limit); void refreshTasks(false); });
    $("next-task-page").addEventListener("click", () => { if (U.busy || loading) return; filters.offset += filters.limit; void refreshTasks(false); });
    $("task-poll").addEventListener("change", schedulePoll);
    $("task-close").addEventListener("click", closeTask);
    $("task-load-preview").addEventListener("click", loadPreview);
    $("task-copy-id").addEventListener("click", copyTaskId);
    $("task-dialog").addEventListener("cancel", (event) => { event.preventDefault(); closeTask(); });
    $("task-refresh-detail").addEventListener("click", () => { if (task && !U.busy) readDetail(taskId(task)).catch((error) => U.notify(U.message(error), true)); });
    $("task-view-asset").addEventListener("click", () => { if (task?.asset_id) U.navigate("gallery", { asset_id: task.asset_id, gallery_filters: galleryFilters }); });
    $("task-cancel").addEventListener("click", () => task && mutateTask("cancel", task));
    $("task-retry").addEventListener("click", () => task && mutateTask("retry", task));
    document.addEventListener("photo:lock", () => { updatePagination(); updateDetailControls(); schedulePoll(); });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") schedulePoll();
      else if (U.activeView === "tasks" && $("task-poll").checked && !U.busy && !loading) void refreshTasks(true);
      else schedulePoll();
    });
    document.addEventListener("photo:receipt", () => { if (U.activeView === "tasks" && !U.busy && !loading && document.visibilityState !== "hidden") void refreshTasks(false); });
    document.addEventListener("photo:view", schedulePoll);
    window.addEventListener("pagehide", () => { disposed = true; if (pollingTimer !== null) clearTimeout(pollingTimer); });
  }
  let bound = false;
  async function start(state) {
    if (U.plainObject(state.gallery_filters)) galleryFilters = state.gallery_filters;
    if (!bound) { bind(); bound = true; }
    $("busy-label").textContent = "";
    updateDetailControls();
    await refreshTasks(false);
    if (typeof state.task_id === "string" && state.task_id) await openTask(state.task_id);
  }
  U.registerView("tasks", start);
})();
