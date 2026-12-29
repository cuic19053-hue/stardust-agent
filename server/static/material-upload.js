(() => {
  "use strict";

  function create({ state, api, observe = api }) {
    let tusLoading;

    function loadTusUpload() {
      if (window.tus?.Upload) return Promise.resolve(window.tus.Upload);
      tusLoading ??= new Promise((resolve, reject) => {
        const script = document.createElement("script");
        const failed = () => {
          clearTimeout(timer);
          script.remove();
          reject(new Error("断点续传组件加载失败，请重新选择同一文件重试。"));
        };
        const timer = setTimeout(failed, 15000);
        script.src = "/static/vendor/tus-js-client-4.3.1.js";
        script.onload = () => {
          if (!window.tus?.Upload) return failed();
          clearTimeout(timer);
          resolve(window.tus.Upload);
        };
        script.onerror = failed;
        document.head.append(script);
      }).catch(error => {
        tusLoading = null;
        throw error;
      });
      return tusLoading;
    }

    function uploadLimitMB() {
      const bytes = Number(state.authConfig?.max_upload_bytes);
      return Math.floor((bytes > 0 ? Math.min(bytes, 50_000_000) : 50_000_000) / 1_000_000);
    }

    function oversizedUploadError(files) {
      const max = uploadLimitMB();
      const oversized = Array.from(files).filter(file => file.size > max * 1_000_000);
      return oversized.length
        ? `${oversized.map(file => `“${file.name}”`).join("、")}超过上传上限：单个文件最大 ${max} MB，请压缩或拆分后重试。`
        : "";
    }

    async function uploadFilesToCloud(fileList, kind, projectId = state.project.id, isLeader = false, reportProgress = () => {}, expectedPhoto, reportReceipt = () => {}) {
      if (!state.authClient || !state.authSession?.user?.id) {
        throw new Error("登录状态已失效，请重新登录后上传。");
      }
      const owner = state.authSession.user.id;
      const checkAccount = () => {
        if (state.authSession?.user?.id !== owner) throw new Error("登录账号已更改，请切回原账号后继续上传。");
      };
      const mimeByExtension = {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pdf": "application/pdf",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
      };
      function documentReceipt(response, id) {
        const items = response?.documents;
        if (Array.isArray(items) && items.length === 1 && items[0]?.document?.id === id) return items[0];
      }

      function registrationRejected(error) {
        const status = error?.status;
        // Older servers wrapped uncertain storage/database writes in a 422.
        if (status === 422 && error.message?.startsWith("云端材料登记失败")) return false;
        return status >= 400 && status < 500 && status !== 408;
      }

      const documents = [];
      let recognition = Promise.resolve();
      function record(index, item) {
        documents[index] = item;
        reportReceipt(index, item);
      }

      function failed(error, name, saved, registrationSent = false) {
        const item = { document: saved || { original_name: name }, error: error?.message || "未收到上传结果。" };
        if (saved) {
          item.processing_status = "unknown";
          item.error = `原文件已保存，识别进度待确认。${item.error}`;
        } else if (registrationSent && !registrationRejected(error)) {
          item.save_status = "unknown";
        }
        return item;
      }

      async function recognize(index, saved) {
        try {
          checkAccount();
          record(index, { document: saved, processing_status: "running" });
          const processed = await observe(`/api/documents/${saved.id}/process`, { method: "POST" },
            120000, "未收到识别结果，请稍后核对材料状态。");
          const item = documentReceipt(processed, saved.id);
          if (!item || (!item.error && !["ready", "needs_review", "error"].includes(item.document.extraction_status)))
            throw new Error("未收到该材料的处理结果。");
          if (item.document.extraction_status === "error" && !item.error)
            item.error = item.document.extraction_warning || "识别失败，请重试。";
          record(index, item);
        } catch (error) {
          record(index, failed(error, saved.original_name, saved));
        }
      }

      for (const [index, file] of fileList.entries()) {
        const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
        const contentType = file.type || mimeByExtension[extension] || "application/octet-stream";
        const max = Math.min(state.authConfig?.max_upload_bytes || 50_000_000, 50_000_000);
        if (!mimeByExtension[extension] || (kind === "photo" && !extension.match(/^\.(png|jpe?g|webp)$/))) {
          record(index, { error: "暂不支持该文件格式。", document: { original_name: file.name } });
          continue;
        }
        if (!file.size || file.size > max) {
          record(index, { error: `文件为空或超过 ${Math.floor(max / 1_000_000)} MB。`, document: { original_name: file.name } });
          continue;
        }
        let registrationSent = false;
        let saved;
        try {
          checkAccount();
          const progress = message => reportProgress(`${index + 1}/${fileList.length} · ${message}`);
          const direct = state.authConfig?.direct_spring === true;
          const endpoint = !direct && state.authConfig?.storage_upload_endpoint;
          if (!direct && !endpoint && file.size > 4_000_000)
            throw new Error("大文件通道尚未启用，请联系管理员完成 Cloudflare 配置；不要反复重传。");
          progress(`${file.name}：正在准备文件…`);
          const intent = await cloudUploadIntent(file, isLeader ? "leader-photo" : kind, projectId);
          checkAccount();
          if (!intent.uploaded) {
            if (endpoint) {
              await uploadResumable(file, intent, contentType, endpoint, progress);
            } else {
              progress(`${file.name}：正在上传原文件…`);
              const bucket = state.authClient.storage.from("stardust-project-files");
              // The SDK's default Blob field has an empty name. Tomcat expects a named multipart part.
              const body = direct ? new FormData() : file;
              if (direct) body.append("file", file);
              const { error } = await bucket.upload(intent.storagePath, body, { contentType, upsert: false });
              if (error) {
                // A lost success response can leave the immutable object in place.
                // Verify the bytes before using it to finish the interrupted registration.
                checkAccount();
                const duplicate = Number(error.statusCode ?? error.status) === 409 ||
                  ["Duplicate", "ResourceAlreadyExists", "KeyAlreadyExists"].includes(error.code || error.error);
                if (!duplicate) throw error;
                const { data } = await bucket.download(intent.storagePath);
                if (!data || data.size !== file.size || await fileDigest(data) !== await fileDigest(file)) throw error;
              }
            }
            intent.uploaded = true;
            try { localStorage.setItem(intent.key, JSON.stringify(intent)); } catch {}
          }
          checkAccount();
          progress(`${file.name}：原文件已上传，正在登记…`);
          registrationSent = true;
          const registered = await observe(`/api/projects/${projectId}/documents/from-storage`, {
            method: "POST",
            headers: { "Content-Type": "application/json", ...(isLeader && expectedPhoto
              ? { "X-Expected-Leader-Photo": expectedPhoto } : {}) },
            body: JSON.stringify({
              document_id: intent.documentId,
              original_name: file.name,
              storage_path: intent.storagePath,
              kind,
              content_type: contentType,
              process_now: false,
              is_leader: isLeader,
            }),
          }, 30000, "材料登记结果待确认。");
          saved = documentReceipt(registered, intent.documentId)?.document;
          if (!saved) throw new Error("未收到该材料的登记结果。");
          if (!saved.original_name) saved = { ...saved, original_name: file.name };
          // An acknowledged material survives parsing errors/timeouts and can be retried by ID.
          try { localStorage.removeItem(intent.key); } catch {}
          checkAccount();
          record(index, { document: saved, processing_status: "queued" });
          // At most one recognition per batch; upload and registration can continue independently.
          const registeredDocument = saved;
          recognition = recognition.then(() => recognize(index, registeredDocument));
        } catch (error) {
          record(index, failed(error, file.name, saved, registrationSent));
        }
      }
      reportProgress("原文件上传阶段已结束，正在等待文字识别…");
      await recognition;
      return { documents };
    }

    async function fileDigest(file) {
      // Small legacy fingerprints cover every byte. Keep those resumable URLs.
      // For larger attachments hash every block with bounded browser memory.
      let data;
      if (file.size <= 131072) {
        data = await new Blob([file.slice(0, 65536), file.slice(Math.max(0, file.size - 65536))]).arrayBuffer();
      } else {
        const hashes = [];
        const blockSize = 2 * 1024 * 1024;
        for (let offset = 0; offset < file.size; offset += blockSize) {
          const block = await file.slice(offset, offset + blockSize).arrayBuffer();
          hashes.push(await crypto.subtle.digest("SHA-256", block));
        }
        data = await new Blob(hashes).arrayBuffer();
      }
      return [...new Uint8Array(await crypto.subtle.digest("SHA-256", data))]
        .map(byte => byte.toString(16).padStart(2, "0")).join("");
    }

    async function cloudUploadIntent(file, kind, projectId) {
      const uid = state.authSession.user.id;
      const digest = await fileDigest(file);
      const version = file.size <= 131072 ? "v1" : "v2";
      const key = `stardust-upload-${version}:${uid}:${projectId}:${kind}:${encodeURIComponent(file.name)}:${file.size}:${file.lastModified}:${digest}`;
      try {
        const previous = JSON.parse(localStorage.getItem(key) || "null");
        if (previous && /^[a-f0-9]{32}$/.test(previous.documentId)
            && previous.storagePath === `${uid}/${projectId}/${previous.documentId}${file.name.slice(file.name.lastIndexOf(".")).toLowerCase()}`
            && Date.now() - previous.createdAt < 23 * 3600_000) return { ...previous, key };
      } catch {}
      const documentId = crypto.randomUUID().replaceAll("-", "");
      const intent = { key, documentId,
        storagePath: `${uid}/${projectId}/${documentId}${file.name.slice(file.name.lastIndexOf(".")).toLowerCase()}`,
        createdAt: Date.now(), uploaded: false };
      try { localStorage.setItem(key, JSON.stringify(intent)); } catch {}
      return intent;
    }

    async function uploadResumable(file, intent, contentType, endpoint, reportProgress = () => {}) {
      const expectedUser = state.authSession.user.id;
      // Only accept our own dedicated route; never send a JWT to a supplied external URL.
      if (endpoint !== "/uploads/resumable") throw new Error("上传通道配置无效。");
      reportProgress(`${file.name}：正在连接断点续传通道…`);
      const health = await fetch("/uploads/health", { cache: "no-store" });
      if (!health.ok || !(health.headers.get("content-type") || "").includes("application/json"))
        throw new Error("大文件通道暂不可用，请联系管理员检查 Worker 路由。");
      const Upload = await loadTusUpload();
      await new Promise((resolve, reject) => {
        const uploader = new Upload(file, {
          endpoint,
          chunkSize: 6 * 1024 * 1024,
          retryDelays: [0, 1000, 3000, 5000, 10000],
          uploadDataDuringCreation: false,
          removeFingerprintOnSuccess: true,
          fingerprint: async () => intent.key,
          metadata: { bucketName: "stardust-project-files", objectName: intent.storagePath, contentType, cacheControl: "0" },
          onBeforeRequest: async (request) => {
            const url = new URL(request.getURL(), window.location.origin);
            if (url.origin !== window.location.origin || !/^\/uploads\/resumable(?:\/[^/]+)?$/.test(url.pathname))
              throw new Error("上传续传地址无效。");
            const { data, error } = await state.authClient.auth.getSession();
            if (error || !data.session?.access_token || data.session.user.id !== expectedUser
                || state.authSession?.user?.id !== expectedUser) throw new Error("登录已失效，请重新登录后继续上传。");
            request.setHeader("Authorization", `Bearer ${data.session.access_token}`);
          },
          onProgress: (sent, total) => {
            reportProgress(`${file.name}：正在上传 ${Math.floor(sent / total * 100)}%（断网后可重新选择同一文件续传）`);
          },
          onError: (error) => {
            const status = error.originalResponse?.getStatus();
            reject(new Error(status === 413 ? "文件超过云端存储桶允许的大小，请联系管理员。"
              : status === 401 ? "登录已过期，请重新登录后选择同一文件继续上传。"
              : "文件上传中断，请重新选择同一文件续传；如持续失败，请联系管理员。"));
          },
          onSuccess: resolve,
        });
        // Blocked localStorage must not prevent a new upload; it only disables cross-refresh resume.
        uploader.findPreviousUploads().catch(() => []).then(previous => {
          const valid = previous.find(item => {
            try {
              const url = new URL(item.uploadUrl, window.location.origin);
              return url.origin === window.location.origin && url.pathname.startsWith("/uploads/resumable/");
            } catch { return false; }
          });
          if (valid) uploader.resumeFromPreviousUpload(valid);
          uploader.start();
        }).catch(reject);
      });
    }

    return { uploadLimitMB, oversizedUploadError, uploadFilesToCloud, cloudUploadIntent, uploadResumable };
  }

  window.MaterialUpload = { create };
})();
