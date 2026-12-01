(() => {
  const $ = id => document.getElementById(id);
  const roles = { notice: "通知解析", interview: "材料访谈", writer: "章节改写", verifier: "独立核查" };
  const statuses = {
    ready: "已就绪", completed: "已完成", passed: "通过", issues: "需修改",
    needs_confirmation: "待学生确认", needs_review: "待核对", skipped: "未执行",
    unchanged: "上限未变化", no_change: "无需调整", blocked: "已停止", rules: "规则核对",
  };
  let session = null;

  function el(tag, value, className) {
    const node = document.createElement(tag);
    if (value != null) node.textContent = String(value);
    if (className) node.className = className;
    return node;
  }

  function active(view) {
    return session === view && view.host.state.authSession?.user?.id === view.owner && view.active();
  }

  function status(message) { $("amendmentStatus").textContent = message; }

  function clearResults() {
    $("amendmentResults").replaceChildren();
    $("amendmentInterview").hidden = true;
    for (const field of ["amendmentItem", "amendmentOldAmount", "amendmentNewAmount"]) $(field).value = "";
  }

  function clear() {
    session = null;
    const panel = $("amendmentPanel");
    panel.classList.add("hidden");
    panel.open = false;
    $("amendmentModel").checked = false;
    $("amendmentPrevious").replaceChildren();
    $("amendmentCurrent").replaceChildren();
    $("amendmentReceipt").replaceChildren();
    clearResults();
    status("");
  }

  function updateModel() {
    if (!session) return;
    const config = session.host.state.llmConfig;
    const cost = config.provider === "preset" ? "平台模型按实际用量扣积分"
      : config.provider === "ollama" ? "使用本地 Ollama，不扣平台积分" : "自带 API Key，由你的服务商计费";
    $("amendmentModelHint").textContent = $("amendmentModel").checked
      ? `本次将把通知、相关章节和确认的调整交给当前模型。首轮最多调用 8 次。核查要求返修时，写作与核查可再运行一轮，单次预览合计最多 12 次。${cost}。`
      : "当前使用免费规则预览，不调用模型。";
    $("amendmentPreview").textContent = $("amendmentModel").checked ? "运行模型协作" : "预览通知变更";
  }

  function controls(view) {
    const previous = $("amendmentPrevious").value;
    const current = $("amendmentCurrent").value;
    $("amendmentPreview").disabled = view.busy || !previous || !current || previous === current;
    for (const id of ["amendmentPrevious", "amendmentCurrent", "amendmentModel", "amendmentConfirm",
      "amendmentItem", "amendmentOldAmount", "amendmentNewAmount"]) $(id).disabled = view.busy;
    const apply = $("amendmentApply");
    if (apply) apply.disabled = view.busy || !view.selected.size || !view.preview || view.stale;
  }

  function resetPreview(view) {
    view.preview = null;
    view.adjustment = null;
    view.selected.clear();
    view.stale = false;
    clearResults();
    status($("amendmentPrevious").value && $("amendmentPrevious").value === $("amendmentCurrent").value
      ? "请选择两份不同的通知。" : "");
    updateModel();
    controls(view);
  }

  function mount(host) {
    const project = host.state.project;
    if (!project || (project.state?.skill_id ?? "innovation-research") !== "innovation-research") {
      clear();
      return;
    }
    const docs = (project.documents || []).filter(d => d.kind === "official" && d.confirmed &&
      d.confirmation_origin === "user" && d.extraction_status === "ready" && d.extracted_text?.trim());
    const owner = host.state.authSession?.user?.id;
    const docVersion = JSON.stringify(docs.map(d => [d.id, d.review_revision, d.original_name]));
    if (session?.id === project.id && session.owner === owner && session.docVersion === docVersion) {
      session.host = host;
      renderReceipt(session);
      if (session.preview && session.preview.revision !== project.material_revision && !session.busy) {
        session.stale = true;
        status("项目内容已更新。请重新预览当前版本后再采用修改。");
      }
      updateModel();
      controls(session);
      return;
    }
    clear();
    const view = { host, id: project.id, owner, docVersion, active: host.captureView().active,
      selected: new Set(), preview: null, adjustment: null, busy: false, stale: false };
    session = view;
    renderReceipt(view);
    $("amendmentPanel").classList.remove("hidden");
    const nameCounts = new Map();
    for (const doc of docs) nameCounts.set(doc.original_name, (nameCounts.get(doc.original_name) || 0) + 1);
    for (const id of ["amendmentPrevious", "amendmentCurrent"]) {
      const select = $(id);
      const placeholder = el("option", "选择已确认的通知");
      placeholder.value = "";
      select.append(placeholder);
      for (const doc of docs) {
        const opt = el("option", nameCounts.get(doc.original_name) > 1
          ? `${doc.original_name} · ${doc.created_at || doc.id}` : doc.original_name);
        opt.value = doc.id;
        select.append(opt);
      }
      select.value = "";
      select.onchange = () => resetPreview(view);
    }
    $("amendmentMaterials").onclick = () => { if (active(view)) host.focusMaterials(); };
    $("amendmentPreview").onclick = () => preview(view, null);
    $("amendmentModel").onchange = () => resetPreview(view);
    $("amendmentInterview").onsubmit = event => {
      event.preventDefault();
      if (!active(view) || view.busy) return;
      const item = $("amendmentItem").value.trim();
      const oldInput = $("amendmentOldAmount").value, newInput = $("amendmentNewAmount").value;
      const oldAmount = Number(oldInput), newAmount = Number(newInput);
      if (!item || !oldInput || !newInput || !Number.isFinite(oldAmount) || !Number.isFinite(newAmount)
          || newAmount < 0 || newAmount >= oldAmount) {
        status("请填写支出项目，并确认新金额小于原金额。");
        return;
      }
      return preview(view, { item, old_amount: oldAmount, new_amount: newAmount, confirmed: true });
    };
    controls(view);
    updateModel();
    if (docs.length < 2) status("请在材料区选择“学校通知（待核验）”，上传两版通知并确认识别文字。");
  }

  function sectionTitle(view, section) {
    return view.host.state.project.outline?.find(row => row.id === section)?.title || section;
  }

  function renderReceipt(view) {
    const box = $("amendmentReceipt");
    box.replaceChildren();
    const records = view.host.state.project.state?.notice_amendments;
    const latest = Array.isArray(records) ? records.at(-1) : null;
    if (!latest) return;
    const details = el("details");
    details.append(el("summary", "上次已采纳的修改与依据"));
    const saved = latest.saved_at;
    const date = saved ? new Date(typeof saved === "number" ? saved * 1000 : saved) : null;
    const info = [`基于草稿版本 ${latest.base_revision}`];
    if (date && Number.isFinite(date.getTime())) info.push(date.toLocaleString());
    details.append(el("p", info.join(" · ")));
    for (const [i, source] of (latest.sources || []).entries()) {
      details.append(sourceBlock(view, i === 0 ? "原通知依据" : "修订通知依据", { ...source, source_name: source.name }));
    }
    if (latest.adjustment?.confirmed) {
      const adj = latest.adjustment;
      details.append(el("p", `学生确认 · ${adj.item}：${adj.old_amount} 元 → ${adj.new_amount} 元`));
    }
    for (const change of latest.changes || []) {
      details.append(el("p", `${sectionTitle(view, change.section)} · ${change.before} → ${change.after}`));
    }
    box.append(details);
  }

  function sourceBlock(view, title, source) {
    const block = el("article");
    block.append(el("strong", title));
    if (!source?.quote) return block;
    block.append(el("p", [source.source_name, source.source_ref].filter(Boolean).join(" · ")), el("blockquote", source.quote));
    const doc = (view.host.state.project.documents || []).find(d => d.id === (source.source_id || source.document_id));
    if (doc && (source.revision == null || doc.review_revision === source.revision)) {
      const open = el("button", "查看材料原件", "button button-small button-secondary");
      open.type = "button";
      open.onclick = () => { if (active(view)) view.host.openDocument(doc); };
      block.append(open);
    }
    return block;
  }

  function showVerification(view, title, verification, container) {
    if (!verification) return;
    const report = el("details");
    report.open = Boolean(verification.findings?.length);
    report.append(el("summary", `${title} · ${statuses[verification.status] || verification.status}`));
    if (verification.reason) report.append(el("p", verification.reason));
    const modelFindings = new Set(verification.model_flagged_ids || []);
    for (const finding of verification.findings || []) {
      const row = el("article");
      row.append(el("strong", sectionTitle(view, finding.section) || "正文"));
      if (modelFindings.has(finding.id)) row.append(el("p", "核查 Agent 标记为尚未解决"));
      row.append(el("blockquote", finding.quote), el("p", finding.reason));
      if (finding.source?.quote) row.append(sourceBlock(view, "核查依据", finding.source));
      else if (finding.source?.confirmed && finding.source.item) {
        row.append(el("p", `学生确认 · ${finding.source.item}：${finding.source.old_amount} 元 → ${finding.source.new_amount} 元`));
      }
      report.append(row);
    }
    container.append(report);
  }

  function showResult(view, result) {
    const box = $("amendmentResults");
    box.replaceChildren();
    box.className = "amendment-results";
    const rows = result.trace || [];
    const modelTrace = result.mode === "agents";
    const hasRevision = modelTrace && rows.some(row => row.round === 2);
    const trace = el("details");
    const title = modelTrace ? [`模型协作记录 · ${result.model || "当前模型"}`] : ["规则执行记录"];
    if (modelTrace && rows.length && rows.every(row => Number.isSafeInteger(row.model_calls) && row.model_calls >= 0)) {
      const total = rows.reduce((sum, row) => sum + row.model_calls, 0);
      title.push(`实际调用 ${total} 次`);
    }
    trace.append(el("summary", title.join(" · ")));
    trace.open = modelTrace && (result.status === "needs_review" || hasRevision);
    for (const row of rows) {
      const entry = el("article");
      const heading = [roles[row.role] || row.role];
      if (row.round === 2) heading.push("复核反馈后的第2轮");
      else if (hasRevision && ["writer", "verifier"].includes(row.role)) heading.push("第1轮");
      heading.push(row.revision_requested ? "要求返修" : statuses[row.status] || row.status);
      entry.append(el("strong", heading.join(" · ")));
      if (modelTrace && Number.isSafeInteger(row.model_calls)) entry.append(el("small", `模型调用 ${row.model_calls} 次`));
      if (row.tools?.length) entry.append(el("p", row.tools.join(" → ")));
      if (row.reason) entry.append(el("p", row.reason));
      trace.append(entry);
    }
    if (rows.length) box.append(trace);
    if (result.notice) {
      const sources = el("div", null, "amendment-sources");
      if (result.notice.reason) sources.append(el("p", result.notice.reason));
      if (result.notice.previous) sources.append(sourceBlock(view, "原通知条款", result.notice.previous));
      if (result.notice.current) sources.append(sourceBlock(view, "修订条款", result.notice.current));
      box.append(sources);
    }
    const finalRoleRows = new Map(rows.map(row => [row.role, row]));
    const stops = modelTrace ? [...finalRoleRows.values()].filter(row => row.status === "needs_review") : [];
    const followup = result.interview?.allow_followup === true && result.interview.status === "needs_confirmation"
      && stops.length === 1 && stops[0].role === "interview";
    const needsReply = (!stops.length || followup) && Boolean(result.interview?.question) &&
      ["needs_confirmation", "needs_review"].includes(result.interview.status);
    $("amendmentInterview").hidden = !needsReply;
    if (needsReply) $("amendmentQuestion").textContent = [result.interview.reason, result.interview.question].filter(Boolean).join(" ");
    else if (result.interview?.reason) box.append(el("p", result.interview.reason));
    showVerification(view, "当前草稿核查", result.verification, box);
    if (stops.length || result.status === "needs_review" || !result.patches?.length) {
      showVerification(view, "候选修改的预检", result.proposed_verification, box);
      return;
    }
    const list = el("div", null, "amendment-patches");
    const groups = new Map();
    for (const patch of result.patches) {
      if (!groups.has(patch.section)) {
        const group = el("fieldset");
        group.append(el("legend", sectionTitle(view, patch.section)));
        list.append(group);
        groups.set(patch.section, group);
      }
      const label = el("label");
      const check = el("input");
      check.type = "checkbox";
      check.value = patch.id;
      check.onchange = () => {
        if (!active(view) || view.preview !== result || view.stale || view.busy) return;
        if (check.checked) view.selected.add(patch.id);
        else view.selected.delete(patch.id);
        controls(view);
      };
      label.append(check, el("span", " 采用此处修改"));
      const row = el("article");
      row.append(label);
      if (patch.quote) row.append(el("blockquote", patch.quote));
      row.append(el("p", `原文　${patch.before}`, "amendment-diff"),
        el("p", `改为　${patch.after}`, "amendment-diff"), el("small", patch.reason));
      groups.get(patch.section).append(row);
    }
    box.append(list);
    showVerification(view, "全部建议的预检", result.proposed_verification, box);
    const apply = el("button", "保存勾选的修改", "button button-primary button-small");
    apply.type = "button";
    apply.id = "amendmentApply";
    apply.disabled = true;
    apply.onclick = () => save(view, result);
    box.append(apply);
  }

  function post(view, action, payload) {
    return view.host.api(`/api/projects/${encodeURIComponent(view.id)}/amendments/${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
  }

  async function preview(view, adjustment) {
    if (!active(view) || view.busy) return;
    const selection = { previous_document_id: $("amendmentPrevious").value, current_document_id: $("amendmentCurrent").value };
    if (!selection.previous_document_id || !selection.current_document_id || selection.previous_document_id === selection.current_document_id) return;
    const model = $("amendmentModel").checked;
    if (model && view.host.state.cloudMode && ["loading", "error"].includes(view.host.state.modelConfigSyncStatus)) {
      status("请先在模型设置中完成配置同步。");
      return;
    }
    const body = { ...selection, mode: model ? "agents" : "rules", adjustment };
    if (model) {
      const { provider, model: name, base_url, api_key } = view.host.state.llmConfig;
      body.llm_config = { provider, model: name, base_url, api_key };
    }
    view.busy = true;
    view.stale = true;
    controls(view);
    status(model ? "正在运行模型协作…" : "正在核对通知和章节…");
    try {
      await view.host.flushEdits();
      if (!active(view)) return;
      const result = await post(view, "preview", body);
      if (!active(view)) return;
      view.selected.clear();
      view.preview = result;
      view.adjustment = adjustment;
      view.stale = false;
      showResult(view, result);
      status(result.status === "needs_review" ? "本次预览有待核对项，请查看依据和执行记录。"
        : result.status === "needs_confirmation" ? "请回答材料访谈中的问题，确认后再生成改稿建议。"
        : result.status === "ready_with_findings" ? "候选修改仍有待核对的问题，请先查看预检结果，再决定逐项采纳。"
        : result.continuation && result.patches?.length ? "已沿用上次确认的预算调整，请核对尚未采纳的修改。"
        : result.patches?.length ? "请逐项核对修改，再保存勾选的部分。" : "预览已完成，正文保持原样。");
    } catch (error) {
      if (active(view)) status(error.message || "预览失败，请重新检查输入。");
    } finally {
      view.busy = false;
      if (session === view) {
        controls(view);
        if (active(view) && model) view.host.refreshBalance();
        if (!active(view)) status("页面切换时本次结果未显示，请刷新当前项目后核对。");
      }
    }
  }

  async function save(view, result) {
    if (!active(view) || view.busy || view.stale || view.preview !== result || !view.selected.size) return;
    const selected = [...view.selected];
    view.busy = true;
    controls(view);
    status("正在核对草稿版本并保存…");
    try {
      await view.host.flushEdits();
      if (!active(view)) return;
      const applied = await post(view, "apply", { previous_document_id: $("amendmentPrevious").value,
        current_document_id: $("amendmentCurrent").value, adjustment: view.adjustment,
        revision: result.revision, snapshot: result.snapshot, offered_ids: result.patches.map(patch => patch.id), selected_ids: selected });
      if (!active(view)) return;
      view.preview = null;
      view.selected.clear();
      clearResults();
      const count = applied.applied.length;
      status(`已保存 ${count} 处修改。可重新预览最新草稿。`);
      showVerification(view, "保存后核查", applied.verification, $("amendmentResults"));
      try {
        await view.host.refreshAfterApply(view.id, applied.material_revision);
      } catch {
        if (active(view)) status(`已保存 ${count} 处修改。刷新草稿失败，请重新打开项目查看。`);
      }
    } catch (error) {
      if (!active(view)) return;
      if (error.status === 409) view.stale = true;
      status(error.status === 409 ? "草稿或依据已变化，请重新预览后再保存。" : (error.message || "保存失败，请核对项目状态。"));
    } finally {
      view.busy = false;
      if (session === view) {
        controls(view);
        if (!active(view)) status("页面切换期间保存结果未显示，请刷新当前项目后核对。");
      }
    }
  }

  window.AmendmentAgents = { mount, clear, updateModel };
})();
