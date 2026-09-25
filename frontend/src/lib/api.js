import axios from "axios";

export const API_BASE = "/api";

const TOKEN_KEY = "ll_session_token";

export function getToken() {
    return localStorage.getItem(TOKEN_KEY);
}
export function setToken(t) {
    if (t) localStorage.setItem(TOKEN_KEY, t);
    else localStorage.removeItem(TOKEN_KEY);
}

const client = axios.create({
    baseURL: API_BASE,
    headers: { "Content-Type": "application/json" },
});

client.interceptors.request.use((cfg) => {
    const t = getToken();
    if (t) cfg.headers.Authorization = `Bearer ${t}`;
    return cfg;
});

export const api = {
    login: (email, password) =>
        client.post("/auth/login", { email, password }).then((r) => r.data),
    register: (payload) =>
        client.post("/auth/register", payload).then((r) => r.data),
    googleExchange: (session_id) =>
        client.post("/auth/google/exchange", { session_id }).then((r) => r.data),
    me: () => client.get("/auth/me").then((r) => r.data),
    logout: () => client.post("/auth/logout").then((r) => r.data),

    businesses: () => client.get("/businesses").then((r) => r.data),
    business: (id) => client.get(`/businesses/${id}`).then((r) => r.data),
    kpis: (id) => client.get(`/businesses/${id}/kpis`).then((r) => r.data),
    briefing: (id) => client.get(`/businesses/${id}/briefing`).then((r) => r.data),
    regenBriefing: (id) =>
        client.post(`/businesses/${id}/briefing/regenerate`).then((r) => r.data),
    profile: (id) => client.get(`/businesses/${id}/profile`).then((r) => r.data),

    reviews: (id, params = {}) =>
        client.get(`/businesses/${id}/reviews`, { params }).then((r) => r.data),
    genReply: (rid) =>
        client.post(`/reviews/${rid}/generate_reply`).then((r) => r.data),

    complaints: (id, params = {}) =>
        client.get(`/businesses/${id}/complaints`, { params }).then((r) => r.data),
    patchComplaint: (cid, patch) =>
        client.patch(`/complaints/${cid}`, patch).then((r) => r.data),

    approvals: (id, status = "pending") =>
        client.get(`/businesses/${id}/approvals`, { params: { status } }).then((r) => r.data),
    decideApproval: (aid, action, edited_payload) =>
        client.post(`/approvals/${aid}/decide`, { action, edited_payload }).then((r) => r.data),

    memory: (id) => client.get(`/businesses/${id}/memory`).then((r) => r.data),
    updateMemory: (id, patch) =>
        client.put(`/businesses/${id}/memory`, patch).then((r) => r.data),
    autonomy: (id) => client.get(`/businesses/${id}/autonomy`).then((r) => r.data),
    updateAutonomy: (id, patch) =>
        client.put(`/businesses/${id}/autonomy`, patch).then((r) => r.data),

    weekly: (id) => client.get(`/businesses/${id}/reports/weekly`).then((r) => r.data),
    genWeekly: (id) =>
        client.post(`/businesses/${id}/reports/generate`).then((r) => r.data),
    askData: (id, question) =>
        client.post(`/businesses/${id}/reports/ask`, { question }).then((r) => r.data),

    chat: (business_id, text, session_id) =>
        client.post("/ai/chat", { business_id, text, session_id }).then((r) => r.data),
    chatHistory: (business_id, session_id) =>
        client.get("/ai/history", { params: { business_id, session_id } }).then((r) => r.data),

    integrationsLegacy: () => client.get("/integrations/status").then((r) => r.data),

    features: () => client.get("/features").then((r) => r.data),

    // Phase 4 — Monitoring & Alerts
    runMonitoring: (id) =>
        client.post(`/businesses/${id}/monitoring/run`).then((r) => r.data),
    alerts: (id, params = {}) =>
        client.get(`/businesses/${id}/alerts`, { params }).then((r) => r.data),
    markAlertRead: (aid) =>
        client.post(`/alerts/${aid}/read`).then((r) => r.data),

    // Phase 4 — Reporting Upgrade
    periodReport: (id, period) =>
        client.get(`/businesses/${id}/reports/period`, { params: { period } }).then((r) => r.data),
    genPeriodReport: (id, period) =>
        client.post(`/businesses/${id}/reports/period/generate`, { period }).then((r) => r.data),
    listPeriodReports: (id, period) =>
        client.get(`/businesses/${id}/reports/list`, { params: period ? { period } : {} }).then((r) => r.data),
    askReport: (rid, question) =>
        client.post(`/reports/${rid}/ask`, { question }).then((r) => r.data),
    reportPdfUrl: (rid) => `${API_BASE}/reports/${rid}/pdf`,
    reportCsvUrl: (rid) => `${API_BASE}/reports/${rid}/csv`,
    downloadReport: async (rid, kind) => {
        // Axios client already has baseURL='/api' — use a relative path
        // so we don't end up with /api/api/... Also set responseType=blob
        // so the auth interceptor still runs and cookie/Bearer is sent.
        const r = await client.get(`/reports/${rid}/${kind}`, {
            responseType: "blob",
        });
        const blob = new Blob([r.data], {
            type: kind === "pdf" ? "application/pdf" : "text/csv",
        });
        const objectUrl = window.URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = objectUrl;
        const cd = r.headers["content-disposition"] || "";
        const match = /filename="?([^"]+)"?/.exec(cd);
        link.download = match ? match[1] : `report.${kind}`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(() => window.URL.revokeObjectURL(objectUrl), 500);
    },
    reportSchedules: (id) =>
        client.get(`/businesses/${id}/report-schedules`).then((r) => r.data),
    saveReportSchedule: (id, payload) =>
        client.put(`/businesses/${id}/report-schedules`, payload).then((r) => r.data),

    // Phase 4 — Super Admin
    adminOverview: () => client.get("/admin/overview").then((r) => r.data),
    adminTenants: () => client.get("/admin/tenants").then((r) => r.data),
    adminUsers: () => client.get("/admin/users").then((r) => r.data),
    adminAuditLog: (params = {}) =>
        client.get("/admin/audit-log", { params }).then((r) => r.data),
    adminAiUsage: (params = {}) =>
        client.get("/admin/ai-usage", { params }).then((r) => r.data),
    adminSetFlag: (tenantId, module, enabled) =>
        client.put(`/admin/tenants/${tenantId}/flags`, { module, enabled }).then((r) => r.data),
    adminModules: () => client.get("/admin/modules").then((r) => r.data),

    onboardingDiscover: (name) =>
        client.post("/onboarding/discover", { name }).then((r) => r.data),
    onboardingConfirm: (payload) =>
        client.post("/onboarding/confirm", payload).then((r) => r.data),

    auditLatest: (id) => client.get(`/businesses/${id}/audit/latest`).then((r) => r.data),
    auditRun: (id) => client.post(`/businesses/${id}/audit/run`).then((r) => r.data),
    auditGet: (auditId) => client.get(`/audits/${auditId}`).then((r) => r.data),
    auditFix: (auditId, issue_id) =>
        client.post(`/audits/${auditId}/fix`, { issue_id }).then((r) => r.data),
    auditFixAll: (auditId, only_safe = true) =>
        client.post(`/audits/${auditId}/fix_all`, { audit_id: auditId, only_safe }).then((r) => r.data),

    // Phase 3
    reviewProtocol: (id) =>
        client.get(`/businesses/${id}/review-protocol`).then((r) => r.data),
    updateReviewProtocol: (id, patch) =>
        client.put(`/businesses/${id}/review-protocol`, patch).then((r) => r.data),
    regenReviewProtocol: (id) =>
        client.post(`/businesses/${id}/review-protocol/regenerate`).then((r) => r.data),

    igComments: (id, params = {}) =>
        client.get(`/businesses/${id}/ig-comments`, { params }).then((r) => r.data),
    commentAction: (cid, action) =>
        client.post(`/ig-comments/${cid}/action`, { action }).then((r) => r.data),
    commentGenReply: (cid) =>
        client.post(`/ig-comments/${cid}/generate_reply`).then((r) => r.data),
    commentModeration: (id) =>
        client.get(`/businesses/${id}/comment-moderation`).then((r) => r.data),
    updateCommentModeration: (id, rules) =>
        client.put(`/businesses/${id}/comment-moderation`, { rules }).then((r) => r.data),

    integrations: (id) =>
        client.get(`/businesses/${id}/integrations`).then((r) => r.data),
    connectIntegration: (id, provider) =>
        client.post(`/businesses/${id}/integrations/${provider}/connect`).then((r) => r.data),
    reconnectIntegration: (id, provider) =>
        client.post(`/businesses/${id}/integrations/${provider}/reconnect`).then((r) => r.data),
    disconnectIntegration: (id, provider) =>
        client.post(`/businesses/${id}/integrations/${provider}/disconnect`).then((r) => r.data),
    syncIntegration: (id, provider) =>
        client.post(`/businesses/${id}/integrations/${provider}/sync`).then((r) => r.data),
};

export default api;
