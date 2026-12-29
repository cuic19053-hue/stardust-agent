(() => {
  "use strict";
  const $ = selector => document.querySelector(selector);
  const sameOriginOptions = { mode: "same-origin", redirect: "error", referrerPolicy: "strict-origin" };
  const state = {
    authClient: null,
    authStatus: "loading",
    authBusy: false,
    authInitializing: false,
    authConfig: null,
    authSubscription: null,
    authSession: null,
    authMode: "signin",
    turnstileSiteKey: "",
    turnstileWidgetId: null,
    turnstileToken: "",
    cloudMode: false,
    appStarted: false,
  };
  let workspace;
  let loadingWorkspace;
  let sdk;

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = src;
      const timer = setTimeout(fail, 20000);
      function fail() {
        clearTimeout(timer);
        script.remove();
        reject(new Error("组件加载失败"));
      }
      script.onload = () => { clearTimeout(timer); resolve(); };
      script.onerror = fail;
      document.head.append(script);
    });
  }

  function loadWorkspaceAssets() {
    if (workspace) return;
    loadingWorkspace ||= window.loadWorkbench();
    return loadingWorkspace;
  }

  async function openWorkspace(session) {
    state.authSession = session;
    if (state.appStarted) return;
    try {
      if (!workspace) {
        $("#authGate").hidden = true;
        $("#startupScreen").hidden = false;
        if (!$("#startupScreen").dataset.failed) $("#startupStatus").textContent = "正在打开工作台…";
        await loadWorkspaceAssets();
      }
      if (!workspace) throw new Error("工作台组件未就绪");
      if (session && state.authSession?.user?.id !== session.user.id) return;
      await workspace.open(state.authConfig, state.authSession);
    } catch {
      if (!$("#startupScreen").dataset.failed) {
        $("#startupScreen").dataset.failed = "true";
        $("#startupStatus").textContent = "工作台组件加载失败，请重新加载。";
      }
      $("#reloadWorkbench").hidden = false;
    }
  }

  function sameOriginAuthFetch(supabaseUrl, direct = false) {
    return async (input, options) => {
      const upstream = new URL(supabaseUrl);
      const url = new URL(input.url || input, upstream);
      let proxy;
      if (url.origin === upstream.origin) {
        if (url.pathname.startsWith("/auth/v1/")) {
          proxy = `/api/auth/proxy/${url.pathname.slice(9)}${url.search}`;
        } else if (url.pathname.startsWith("/storage/v1/")) {
          proxy = `/api/storage/proxy/${url.pathname.slice(12)}${url.search}`;
        }
      }
      if (!proxy) {
        if (direct) throw new Error("此服务不支持该 SDK 请求。");
        return fetch(input, options);
      }
      const target = typeof Request !== "undefined" && input instanceof Request
        ? new Request(new URL(proxy, window.location.origin), input) : proxy;
      return fetch(target, { ...options, ...sameOriginOptions });
    };
  }

  function updateTurnstileState() {
    const slot = $("#turnstileWidget");
    if (!slot) return;
    const isSignup = state.authMode === "signup";
    if (!isSignup || !state.turnstileSiteKey) {
      slot.classList.add("hidden");
      return;
    }
    slot.classList.remove("hidden");
    const renderWidget = () => {
      if (!window.turnstile || state.turnstileWidgetId !== null) return;
      try {
        state.turnstileWidgetId = window.turnstile.render("#turnstileWidget", {
          sitekey: state.turnstileSiteKey,
          callback: (token) => {
            state.turnstileToken = token;
            const feedback = $("#authFeedback");
            if (feedback && feedback.textContent === "请先完成人机安全验证。") {
              feedback.textContent = "";
            }
          },
          "expired-callback": () => {
            state.turnstileToken = "";
          },
          "error-callback": () => {
            state.turnstileToken = "";
          },
          theme: "auto",
          ...(window.innerWidth < 360 ? { size: "compact" } : {}),
        });
      } catch (err) {
        console.warn("Turnstile render error:", err);
      }
    };
    if (window.turnstile) {
      renderWidget();
    } else {
      if (document.getElementById("turnstileScript")) return;
      const script = document.createElement("script");
      script.id = "turnstileScript";
      script.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
      script.onload = () => updateTurnstileState();
      script.onerror = () => {
        script.remove();
        $("#authFeedback").textContent = "注册验证加载失败，请稍后重新打开注册。";
      };
      document.head.append(script);
    }
  }

  function syncAuthControls() {
    const ready = state.authStatus === "ready" && Boolean(state.authClient?.auth);
    $("#authForm").hidden = !ready;
    $("#authIntro").hidden = !ready;
    $("#authTitle").textContent = ready
      ? state.authMode === "signup" ? "创建你的项目空间" : "登录你的项目空间"
      : "连接登录服务";
    const submit = $("#authSubmitBtn");
    submit.disabled = !ready || state.authBusy;
    submit.textContent = state.authBusy
      ? state.authMode === "signup" ? "正在创建账号…" : "正在登录…"
      : state.authMode === "signup" ? "创建账号" : "登录";
    $("#authModeToggle").hidden = !ready;
    $("#authModeToggle").disabled = !ready || state.authBusy;
    $("#retryAuthBtn").hidden = state.authStatus !== "error";
  }

  function showAuthGate(message = "") {
    state.appStarted = false;
    $("#appShell").hidden = true;
    $("#authGate").hidden = false;
    $("#startupScreen").hidden = true;
    $("#signOutBtn").classList.add("hidden");
    $("#authFeedback").textContent = message;
    $("#authFeedback").className = state.authStatus === "error" ? "auth-feedback error" : "auth-feedback";
    syncAuthControls();
    updateTurnstileState();
  }

  async function initializeCloudAuth(config) {
    if (state.authInitializing) return;
    state.authConfig = config;
    state.cloudMode = config.direct_spring === true || Boolean(config.cloud_mode);
    state.turnstileSiteKey = config.turnstile_site_key || "";
    if (!state.cloudMode) {
      await openWorkspace(null);
      return;
    }
    if (!window.supabase?.createClient) {
      state.authClient = null;
      state.authStatus = "error";
      showAuthGate("登录组件加载失败，请点击“重新连接登录服务”。");
      return;
    }
    state.authInitializing = true;
    state.authStatus = "loading";
    state.authClient = null;
    state.authSubscription?.unsubscribe();
    state.authSubscription = null;
    syncAuthControls();
    $("#startupStatus").textContent = "正在检查登录状态…";
    const connection = new AbortController();
    let timer;
    let data;
    try {
      const direct = config.direct_spring === true;
      // Keep the SDK's existing session key when the service moves to Spring.
      const sdkOrigin = direct ? window.location.origin : config.supabase_url;
      const auth = { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true };
      if (direct && config.supabase_url)
        auth.storageKey = `sb-${new URL(config.supabase_url).hostname.split(".")[0]}-auth-token`;
      const authFetch = sameOriginAuthFetch(sdkOrigin, direct);
      const client = window.supabase.createClient(
        sdkOrigin,
        config.supabase_publishable_key,
        {
          auth,
          global: { fetch: (input, options) => authFetch(input, { signal: connection.signal, ...options }) },
        }
      );
      const result = await Promise.race([
        client.auth.getSession(),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("登录状态检查超时。")), 10000); }),
      ]);
      if (result.error) throw result.error;
      data = result.data;
      state.authClient = client;
      state.authStatus = "ready";
    } catch {
      connection.abort();
      state.authStatus = "error";
      showAuthGate("无法初始化登录服务，请点击“重新连接登录服务”或稍后重试。");
      return;
    } finally {
      clearTimeout(timer);
      state.authInitializing = false;
      syncAuthControls();
    }
    const subscription = state.authClient.auth.onAuthStateChange((event, session) => {
      const changedAccount = session?.user?.id && state.authSession?.user?.id
        && state.authSession.user.id !== session.user.id;
      if (changedAccount || (!session && event === "SIGNED_OUT")) {
        workspace?.reset();
        state.appStarted = false;
      }
      state.authSession = session;
      if (session && !state.appStarted) {
        // Leave the SDK callback lock before starting requests in the workspace.
        setTimeout(() => {
          if (state.authSession?.user?.id === session.user.id) void openWorkspace(state.authSession);
        }, 0);
      } else if (!session && event === "SIGNED_OUT") showAuthGate("已退出登录。");
    });
    state.authSubscription = subscription.data.subscription;
    if (data.session) await openWorkspace(data.session);
    else showAuthGate();
  }

  function authFailureMessage(error) {
    const message = error?.message || "";
    if (error?.status === 429 || /rate limit/i.test(message)) return "操作过于频繁，请稍后再试。";
    if (/invalid login credentials/i.test(message)) return "邮箱或密码错误，请重新核对。";
    if (/email not confirmed/i.test(message)) return "请先完成邮箱验证后登录。";
    if (/user already registered/i.test(message)) return "该邮箱已注册，请返回登录。";
    if (error?.code === "weak_password") return "密码强度不足，请使用至少 8 位的更强密码。";
    if (error?.name === "AuthRetryableFetchError" || /Failed to fetch|NetworkError|fetch failed|Load failed/i.test(message)) {
      return "无法连接登录服务，请稍后重试或检查网络。";
    }
    if (error?.name === "AuthApiError" && /[\u4e00-\u9fff]/.test(message)) return message;
    return state.authMode === "signup"
      ? "暂时无法确认注册结果，请先尝试登录，或稍后重试。"
      : "登录服务响应异常，请刷新页面后重试。";
  }

  async function submitAuthForm(event) {
    event.preventDefault();
    const feedback = $("#authFeedback");
    if (state.authBusy) return;
    if (state.authStatus !== "ready" || !state.authClient?.auth) {
      feedback.className = "auth-feedback error";
      feedback.textContent = state.authStatus === "loading"
        ? "登录组件正在初始化，请稍候；当前尚未发送注册或登录请求。"
        : "登录服务尚未就绪，请点击“重新连接登录服务”；无需更换邮箱或密码。";
      syncAuthControls();
      return;
    }
    const authClient = state.authClient;
    const email = $("#authEmail").value.trim().toLowerCase();
    const password = $("#authPassword").value;

    if (state.authMode === "signup") {
      if (Array.from(password).length < 8) {
        feedback.className = "auth-feedback error";
        feedback.textContent = "密码长度至少需要 8 个字符。";
        return;
      }
      const domain = (email.split("@")[1] || "").toLowerCase();
      const allowedDomains = ["qq.com", "foxmail.com", "163.com", "126.com", "sina.com", "gmail.com", "outlook.com", "hotmail.com"];
      const isEdu = domain === "edu.cn" || domain.endsWith(".edu.cn");
      if (!allowedDomains.includes(domain) && !isEdu) {
        feedback.className = "auth-feedback error";
        feedback.textContent = "为保障服务稳定，注册仅支持 QQ邮箱、163/126、高校教育网 (edu.cn)、Gmail、Outlook 等正规邮箱。";
        return;
      }
    }

    if (state.authMode === "signup" && state.turnstileSiteKey) {
      if (!state.turnstileToken) {
        feedback.className = "auth-feedback error";
        feedback.textContent = "请先完成人机安全验证。";
        return;
      }
    }

    state.authBusy = true;
    if (window.loadWorkbench && state.authMode === "signin") {
      void loadWorkspaceAssets()?.catch(() => {});
    }
    syncAuthControls();
    feedback.className = "auth-feedback";
    feedback.textContent = state.authMode === "signup" ? "正在创建账号…" : "正在登录…";
    try {
      const signupOptions = {
        emailRedirectTo: window.location.origin,
      };
      if (state.turnstileToken) {
        signupOptions.captchaToken = state.turnstileToken;
      }

      // SDK 的全部 Auth 请求已由 global.fetch 定向到同源代理，保留官方会话管理。
      const result = state.authMode === "signup"
        ? await authClient.auth.signUp({ email, password, options: signupOptions })
        : await authClient.auth.signInWithPassword({ email, password });
      if (result.error) throw result.error;
      if (result.data?.session) {
        $("#authPassword").value = "";
        await openWorkspace(result.data.session);
      } else if (state.authMode === "signup" && result.data?.user?.id) {
        feedback.textContent = "账号已创建。请查收邮箱并完成验证后登录。";
        feedback.classList.add("success");
      } else {
        feedback.textContent = authFailureMessage();
        feedback.classList.add("error");
      }
    } catch (error) {
      feedback.textContent = authFailureMessage(error);
      feedback.classList.add("error");
    } finally {
      if (window.turnstile && state.turnstileWidgetId !== null && state.authMode === "signup") {
        try {
          window.turnstile.reset(state.turnstileWidgetId);
        } catch (_) {}
        state.turnstileToken = "";
      }
      state.authBusy = false;
      syncAuthControls();
    }
  }


  async function connect() {
    const config = await window.workbenchEntryConfig;
    if (!config || (config.direct_spring !== true && typeof config.cloud_mode !== "boolean")) {
      $("#startupScreen").dataset.failed = "true";
      $("#startupStatus").textContent = "暂时无法连接工作台，请重新加载。";
      $("#reloadWorkbench").hidden = false;
      return;
    }
    if (!window.supabase?.createClient && (config.direct_spring || config.cloud_mode)) {
      $("#startupStatus").textContent = "正在连接登录服务…";
      try {
        sdk ||= loadScript($("#authSdk").dataset.src);
        await sdk;
      } catch {
        sdk = null;
      }
    }
    await initializeCloudAuth(config);
  }

  function bind() {
    $("#authForm").addEventListener("submit", submitAuthForm);
    $("#retryAuthBtn").addEventListener("click", () => {
      // No credential resubmission or automatic signup retries.
      if (state.authInitializing || state.authBusy) return;
      if (!state.authConfig) {
        window.location.reload();
      } else {
        $("#authGate").hidden = true;
        $("#startupScreen").hidden = false;
        void connect();
      }
    });
    $("#authModeToggle").addEventListener("click", () => {
      if (state.authStatus !== "ready" || state.authBusy) return;
      state.authMode = state.authMode === "signin" ? "signup" : "signin";
      syncAuthControls();
      $("#authModeToggle").textContent = state.authMode === "signup"
        ? "已有账号？返回登录"
        : "还没有账号？创建账号";
      const password = $("#authPassword");
      const signup = state.authMode === "signup";
      password.autocomplete = signup ? "new-password" : "current-password";
      password.minLength = signup ? 8 : 1;
      password.placeholder = signup ? "至少 8 位" : "请输入密码";
      $("#authFeedback").textContent = "";
      updateTurnstileState();
    });
  }

  window.WorkbenchAuth = {
    state, syncAuthControls, initializeCloudAuth, submitAuthForm, sameOriginAuthFetch,
    attach(options) { workspace = options; },
  };
  if (window.workbenchEntryConfig) {
    document.addEventListener("DOMContentLoaded", () => { bind(); void connect(); });
  }
})();
