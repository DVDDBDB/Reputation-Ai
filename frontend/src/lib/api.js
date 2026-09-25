import axios from "axios";

// Use relative /api base so requests are always same-origin — sidesteps
// the CF ingress cross-subdomain redirect + CORS behaviour.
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

client.interceptors.response.use(
    (r) => r,
    (err) => Promise.reject(err),
);

export const api = {
    // Auth
    login: (email, password) =>
        client.post("/auth/login", { email, password }).then((r) => r.data),
    register: (payload) =>
        client.post("/auth/register", payload).then((r) => r.data),
    googleExchange: (session_id) =>
        client
            .post("/auth/google/exchange", { session_id })
            .then((r) => r.data),
    me: () => client.get("/auth/me").then((r) => r.data),
    logout: () => client.post("/auth/logout").then((r) => r.data),

    // Businesses
    businesses: () => client.get("/businesses").then((r) => r.data),
    business: (id) => client.get(`/businesses/${id}`).then((r) => r.data),
    kpis: (id) => client.get(`/businesses/${id}/kpis`).then((r) => r.data),
    briefing: (id) =>
        client.get(`/businesses/${id}/briefing`).then((r) => r.data),
    regenBriefing: (id) =>
        client
            .post(`/businesses/${id}/briefing/regenerate`)
            .then((r) => r.data),

    // Reviews
    reviews: (id, params = {}) =>
        client
            .get(`/businesses/${id}/reviews`, { params })
            .then((r) => r.data),
    genReply: (reviewId) =>
        client
            .post(`/reviews/${reviewId}/generate_reply`)
            .then((r) => r.data),

    // Complaints
    complaints: (id, params = {}) =>
        client
            .get(`/businesses/${id}/complaints`, { params })
            .then((r) => r.data),
    patchComplaint: (cid, patch) =>
        client.patch(`/complaints/${cid}`, patch).then((r) => r.data),

    // Approvals
    approvals: (id, status = "pending") =>
        client
            .get(`/businesses/${id}/approvals`, { params: { status } })
            .then((r) => r.data),
    decideApproval: (aid, action, edited_payload) =>
        client
            .post(`/approvals/${aid}/decide`, { action, edited_payload })
            .then((r) => r.data),

    // AI Memory + autonomy
    memory: (id) => client.get(`/businesses/${id}/memory`).then((r) => r.data),
    updateMemory: (id, patch) =>
        client.put(`/businesses/${id}/memory`, patch).then((r) => r.data),
    autonomy: (id) =>
        client.get(`/businesses/${id}/autonomy`).then((r) => r.data),
    updateAutonomy: (id, patch) =>
        client.put(`/businesses/${id}/autonomy`, patch).then((r) => r.data),

    // Reports + Q&A
    weekly: (id) =>
        client.get(`/businesses/${id}/reports/weekly`).then((r) => r.data),
    genWeekly: (id) =>
        client.post(`/businesses/${id}/reports/generate`).then((r) => r.data),
    askData: (id, question) =>
        client
            .post(`/businesses/${id}/reports/ask`, { question })
            .then((r) => r.data),

    // AI Manager chat
    chat: (business_id, text, session_id) =>
        client
            .post("/ai/chat", { business_id, text, session_id })
            .then((r) => r.data),
    chatHistory: (business_id, session_id) =>
        client
            .get("/ai/history", { params: { business_id, session_id } })
            .then((r) => r.data),

    // Audit + integrations
    audit: (id) => client.get(`/businesses/${id}/audit`).then((r) => r.data),
    integrations: () =>
        client.get("/integrations/status").then((r) => r.data),
};

export default api;
