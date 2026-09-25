import React, { useState } from "react";
import { useApp } from "@/lib/store";
import { useNavigate } from "react-router-dom";
import api from "@/lib/api";
import {
    Loader2,
    Search,
    Globe,
    Instagram,
    Facebook,
    Linkedin,
    Phone,
    MapPin,
    Building2,
    FileText,
    CheckCircle2,
    XCircle,
    Edit3,
    RefreshCw,
    ExternalLink,
    Sparkles,
    Image as ImageIcon,
    MapPinned,
    ArrowRight,
    AlertTriangle,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Textarea } from "@/components/ui/textarea";
import {
    Dialog,
    DialogContent,
    DialogHeader,
    DialogTitle,
    DialogFooter,
} from "@/components/ui/dialog";
import { toast } from "sonner";

const FIELD_META = {
    website: { label: "Website", icon: Globe, kind: "website" },
    google_business: { label: "Google Business Profile", icon: MapPinned, kind: "google_business" },
    instagram: { label: "Instagram", icon: Instagram, kind: "instagram" },
    facebook: { label: "Facebook", icon: Facebook, kind: "facebook" },
    linkedin: { label: "LinkedIn", icon: Linkedin, kind: "linkedin" },
    phone: { label: "Phone", icon: Phone, kind: "phone" },
    address: { label: "Address", icon: MapPin, kind: "address" },
    category: { label: "Category", icon: Building2, kind: "category" },
    description: { label: "Description", icon: FileText, kind: "description" },
    logo: { label: "Logo", icon: ImageIcon, kind: "logo" },
};

const FIELD_TO_BIZ = {
    website: "website_url",
    google_business: "google_business_url",
    instagram: "instagram_url",
    facebook: "facebook_url",
    linkedin: "linkedin_url",
    phone: "phone",
    address: "address",
    category: "business_category",
    description: "business_description",
    logo: "logo_url",
};

const ORDER = ["website", "google_business", "instagram", "facebook",
                "linkedin", "phone", "address", "category", "description", "logo"];

function ConfidenceBadge({ level, reason, testid }) {
    const map = {
        HIGH: "border-emerald-500/40 bg-emerald-500/10 text-emerald-100",
        MEDIUM: "border-amber-500/40 bg-amber-500/10 text-amber-100",
        LOW: "border-rose-500/40 bg-rose-500/10 text-rose-100",
    };
    if (!level) return null;
    return (
        <span
            data-testid={testid}
            title={reason || ""}
            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-bold ${map[level]}`}
        >
            {level}
        </span>
    );
}

export default function Onboarding() {
    const { user, loadBusinesses } = useApp();
    const nav = useNavigate();
    const [step, setStep] = useState("name"); // name | candidates | confirm
    const [name, setName] = useState("");
    const [city, setCity] = useState("");
    const [loading, setLoading] = useState(false);
    const [result, setResult] = useState(null);
    const [fields, setFields] = useState({});
    const [rejected, setRejected] = useState({});
    const [confirmedFields, setConfirmedFields] = useState({});
    const [editField, setEditField] = useState(null);
    const [refineField, setRefineField] = useState(null);
    const [refineOptions, setRefineOptions] = useState([]);
    const [refineFeedback, setRefineFeedback] = useState("");
    const [refineBusy, setRefineBusy] = useState(false);
    const [selectedCandidate, setSelectedCandidate] = useState(0);
    const [submitting, setSubmitting] = useState(false);

    const runSearch = async () => {
        if (!name.trim()) return;
        setLoading(true);
        try {
            const r = await api.discoverySearch(name.trim(), city.trim() || null);
            setResult(r);
            const initialFields = {};
            Object.entries(r.fields || {}).forEach(([k, v]) => {
                initialFields[k] = { ...v };
            });
            setFields(initialFields);
            setRejected({});
            setConfirmedFields({});
            // Multi-match check
            if (r.candidates && r.candidates.length >= 2
                    && r.primary_index === null) {
                setStep("candidates");
            } else {
                setStep("confirm");
            }
        } catch (e) {
            toast.error(e?.response?.data?.detail || "Search failed.");
        } finally {
            setLoading(false);
        }
    };

    const applyCandidate = (idx) => {
        if (!result?.candidates?.[idx]) return;
        const c = result.candidates[idx];
        const cf = c.confidence;
        const reason = c.reasons?.join(" · ") || "";
        const next = { ...fields };
        if (c.website) next.website = { value: c.website, confidence: cf, reason };
        if (c.google_business) next.google_business = { value: c.google_business, confidence: cf, reason };
        for (const k of ["instagram", "facebook", "linkedin"]) {
            if (c.socials?.[k]) next[k] = { value: c.socials[k], confidence: cf, reason };
        }
        if (c.phone) next.phone = { value: c.phone, confidence: cf, reason };
        if (c.address) next.address = { value: c.address, confidence: cf, reason };
        if (c.description) next.description = { value: c.description, confidence: cf, reason };
        setFields(next);
        setSelectedCandidate(idx);
        setStep("confirm");
    };

    const confirmField = (fkey) => {
        setConfirmedFields((s) => ({ ...s, [fkey]: true }));
    };

    const rejectField = (fkey) => {
        const cur = fields[fkey];
        if (cur?.value) {
            setRejected((s) => ({ ...s, [cur.value]: true }));
        }
        setFields((s) => ({
            ...s,
            [fkey]: { value: null, confidence: null,
                      reason: "Rejected by user — won't be re-proposed", status: "rejected" },
        }));
        setConfirmedFields((s) => ({ ...s, [fkey]: true }));
    };

    const openEdit = (fkey) => {
        setEditField({ key: fkey, value: fields[fkey]?.value || "" });
    };

    const saveEdit = async () => {
        if (!editField) return;
        const val = editField.value?.trim() || null;
        if (val && ["website", "instagram", "facebook", "linkedin",
                     "google_business"].includes(editField.key)) {
            // Verify the URL
            try {
                const v = await api.discoveryVerifyUrl(val, editField.key, name);
                if (!v.ok) {
                    toast.error(`URL not reachable (HTTP ${v.status}). Please check.`);
                    return;
                }
                if (v.host_matches === false) {
                    toast.error(`URL isn't a ${editField.key} URL.`);
                    return;
                }
                setFields((s) => ({
                    ...s,
                    [editField.key]: {
                        value: v.final_url || val,
                        confidence: "HIGH",
                        reason: "Manually entered by user (URL verified)",
                    },
                }));
            } catch {
                toast.error("Couldn't verify — try again.");
                return;
            }
        } else {
            setFields((s) => ({
                ...s,
                [editField.key]: {
                    value: val,
                    confidence: val ? "HIGH" : null,
                    reason: val ? "Manually entered by user" : "",
                },
            }));
        }
        setConfirmedFields((s) => ({ ...s, [editField.key]: true }));
        setEditField(null);
    };

    const openRefine = async (fkey) => {
        setRefineField(fkey);
        setRefineOptions([]);
        setRefineFeedback("");
        setRefineBusy(true);
        try {
            const excludes = Object.keys(rejected);
            const cur = fields[fkey]?.value;
            if (cur) excludes.push(cur);
            const r = await api.discoveryRefine({
                name, city: city || null, field: fkey,
                exclude_urls: excludes,
                feedback: null,
            });
            setRefineOptions(r.options || []);
        } catch {
            toast.error("Refine failed.");
        } finally {
            setRefineBusy(false);
        }
    };

    const refineWithFeedback = async () => {
        setRefineBusy(true);
        try {
            const excludes = Object.keys(rejected);
            const cur = fields[refineField]?.value;
            if (cur) excludes.push(cur);
            const r = await api.discoveryRefine({
                name, city: city || null, field: refineField,
                exclude_urls: excludes,
                feedback: refineFeedback || null,
            });
            setRefineOptions(r.options || []);
        } catch {
            toast.error("Refine failed.");
        } finally {
            setRefineBusy(false);
        }
    };

    const pickRefinedOption = (opt) => {
        setFields((s) => ({
            ...s,
            [refineField]: {
                value: opt.url,
                confidence: "MEDIUM",
                reason: "Chosen from re-search results",
            },
        }));
        setConfirmedFields((s) => ({ ...s, [refineField]: true }));
        setRefineField(null);
    };

    const submitConfirm = async () => {
        if (!name.trim()) return;
        setSubmitting(true);
        const payload = { name: name.trim(), city: city.trim() || null };
        const confidence = {};
        const reasons = {};
        const confirmed_list = [];
        for (const fkey of ORDER) {
            const f = fields[fkey];
            const bizKey = FIELD_TO_BIZ[fkey];
            if (f?.value) {
                payload[bizKey] = f.value;
                if (f.confidence) confidence[fkey] = f.confidence;
                if (f.reason) reasons[fkey] = f.reason;
                if (confirmedFields[fkey]) confirmed_list.push(fkey);
            }
        }
        payload.discovery_confidence = confidence;
        payload.discovery_reasons = reasons;
        payload.confirmed_fields = confirmed_list;
        payload.rejected_urls = Object.keys(rejected);
        try {
            const r = await api.discoveryConfirm(payload);
            toast.success("Company confirmed — analysis is starting.");
            await loadBusinesses();
            // Route to Company Profile so post-confirmation analysis shows up
            nav("/company-profile");
        } catch (e) {
            toast.error(e?.response?.data?.detail || "Save failed.");
        } finally {
            setSubmitting(false);
        }
    };

    // ---------------- render ----------------

    return (
        <div className="min-h-screen bg-[#090d16] grain text-slate-100">
            <div className="max-w-5xl mx-auto px-6 py-10">
                <div className="mb-6">
                    <div className="label-eyebrow text-indigo-300">
                        {step === "name" ? "Step 1 · Find your business online"
                          : step === "candidates" ? "Step 2 · Pick your business"
                          : "Step 3 · Confirm each detail"}
                    </div>
                    <h1 className="mt-1 text-3xl font-extrabold">
                        {step === "name" ? "Which business are you setting up?"
                          : step === "candidates" ? "We found multiple possible matches"
                          : "We found the following online presence"}
                    </h1>
                    <p className="mt-2 text-sm text-slate-400">
                        Every URL below was actually fetched — we never invent data.
                    </p>
                </div>

                {step === "name" && (
                    <div data-testid="onboarding-name-step" className="surface rounded-2xl p-6 space-y-5">
                        <div>
                            <label className="text-xs mono uppercase tracking-widest text-slate-500">Company name</label>
                            <Input
                                data-testid="onboarding-name-input"
                                value={name}
                                onChange={(e) => setName(e.target.value)}
                                placeholder="e.g. Blue Bottle Coffee"
                                onKeyDown={(e) => e.key === "Enter" && runSearch()}
                                className="mt-1 bg-white/[0.03] border-white/10 text-slate-100 h-11"
                            />
                        </div>
                        <div>
                            <label className="text-xs mono uppercase tracking-widest text-slate-500">City (optional, improves accuracy)</label>
                            <Input
                                data-testid="onboarding-city-input"
                                value={city}
                                onChange={(e) => setCity(e.target.value)}
                                placeholder="e.g. Oakland, CA"
                                onKeyDown={(e) => e.key === "Enter" && runSearch()}
                                className="mt-1 bg-white/[0.03] border-white/10 text-slate-100 h-11"
                            />
                        </div>
                        <Button
                            data-testid="onboarding-search-btn"
                            disabled={loading || !name.trim()}
                            onClick={runSearch}
                            className="bg-indigo-500 hover:bg-indigo-400 text-white gap-2 h-11"
                        >
                            {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Search className="h-4 w-4" />}
                            Search online (real web search)
                        </Button>
                    </div>
                )}

                {step === "candidates" && (
                    <div data-testid="onboarding-candidates-step" className="space-y-3">
                        {(result?.candidates || []).map((c, i) => (
                            <button
                                key={i}
                                data-testid={`candidate-${i}`}
                                onClick={() => applyCandidate(i)}
                                className="w-full text-left surface rounded-2xl p-5 hover:border-indigo-500/40 transition-colors"
                            >
                                <div className="flex items-start justify-between gap-4 flex-wrap">
                                    <div className="min-w-0">
                                        <div className="flex items-center gap-2">
                                            <span className="text-sm font-bold text-slate-100 truncate">{c.headline || c.url}</span>
                                            <ConfidenceBadge level={c.confidence} reason={c.reasons?.join(" · ")} />
                                        </div>
                                        <a className="mt-1 text-xs text-cyan-300 hover:underline flex items-center gap-1" href={c.url} target="_blank" rel="noreferrer">
                                            {c.url} <ExternalLink className="h-3 w-3" />
                                        </a>
                                        <div className="mt-2 text-xs text-slate-400 space-y-0.5">
                                            {c.phone && <div>Phone: {c.phone}</div>}
                                            {c.address && <div>Address: {c.address}</div>}
                                            {c.socials && Object.keys(c.socials).length > 0 && (
                                                <div>Socials: {Object.keys(c.socials).join(", ")}</div>
                                            )}
                                        </div>
                                    </div>
                                    <ArrowRight className="h-4 w-4 text-indigo-300 shrink-0" />
                                </div>
                            </button>
                        ))}
                        <Button
                            data-testid="candidates-back-btn"
                            variant="outline"
                            onClick={() => setStep("name")}
                            className="border-white/10 bg-white/[0.03] text-slate-200"
                        >
                            None of these — try again
                        </Button>
                    </div>
                )}

                {step === "confirm" && (
                    <div data-testid="onboarding-confirm-step" className="space-y-3">
                        {result?.status === "not_found" && (
                            <div className="surface rounded-2xl p-5 flex items-start gap-3 border-amber-500/30">
                                <AlertTriangle className="h-4 w-4 text-amber-300 mt-1" />
                                <div className="text-sm text-amber-100">
                                    We couldn't find "{name}" in real search results. That's
                                    OK — paste your details below manually.
                                </div>
                            </div>
                        )}
                        {ORDER.map((fkey) => {
                            const cfg = FIELD_META[fkey];
                            const f = fields[fkey] || {};
                            const Icon = cfg.icon;
                            const confirmed = confirmedFields[fkey];
                            return (
                                <div
                                    key={fkey}
                                    data-testid={`confirm-row-${fkey}`}
                                    className={`surface rounded-2xl p-4 ${confirmed ? "border-emerald-500/20" : ""}`}
                                >
                                    <div className="flex items-start gap-3 flex-wrap">
                                        <div className="h-8 w-8 rounded-lg bg-white/[0.03] border border-white/5 flex items-center justify-center shrink-0">
                                            <Icon className="h-4 w-4 text-slate-300" />
                                        </div>
                                        <div className="flex-1 min-w-0">
                                            <div className="flex items-center gap-2 flex-wrap">
                                                <span className="text-sm font-semibold text-slate-100">{cfg.label}</span>
                                                <ConfidenceBadge
                                                    level={f.confidence}
                                                    reason={f.reason}
                                                    testid={`confidence-${fkey}`}
                                                />
                                                {confirmed && (
                                                    <Badge variant="outline" className="border-emerald-500/40 bg-emerald-500/10 text-emerald-200 text-[10px]" data-testid={`confirmed-${fkey}`}>Confirmed</Badge>
                                                )}
                                            </div>
                                            <div className="mt-1 text-xs text-slate-400 break-all" data-testid={`value-${fkey}`}>
                                                {f.value || (
                                                    <span className="italic text-slate-500">
                                                        No public data found — click Edit to paste.
                                                    </span>
                                                )}
                                            </div>
                                            {f.reason && (
                                                <div className="mt-1 text-[11px] text-slate-500">
                                                    {f.reason}
                                                </div>
                                            )}
                                        </div>
                                        <div className="flex items-center gap-1">
                                            <Button
                                                size="sm"
                                                variant="outline"
                                                data-testid={`confirm-btn-${fkey}`}
                                                disabled={!f.value}
                                                onClick={() => confirmField(fkey)}
                                                className="h-8 px-2 border-emerald-500/30 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-100"
                                            >
                                                <CheckCircle2 className="h-3.5 w-3.5" />
                                            </Button>
                                            <Button
                                                size="sm"
                                                variant="outline"
                                                data-testid={`edit-btn-${fkey}`}
                                                onClick={() => openEdit(fkey)}
                                                className="h-8 px-2 border-white/10 bg-white/[0.03] hover:bg-white/[0.08] text-slate-200"
                                            >
                                                <Edit3 className="h-3.5 w-3.5" />
                                            </Button>
                                            <Button
                                                size="sm"
                                                variant="outline"
                                                data-testid={`refine-btn-${fkey}`}
                                                disabled={!["website","instagram","facebook","linkedin","google_business"].includes(fkey)}
                                                onClick={() => openRefine(fkey)}
                                                className="h-8 px-2 border-cyan-500/30 bg-cyan-500/10 hover:bg-cyan-500/20 text-cyan-100 disabled:opacity-30"
                                            >
                                                <RefreshCw className="h-3.5 w-3.5" />
                                            </Button>
                                            <Button
                                                size="sm"
                                                variant="outline"
                                                data-testid={`reject-btn-${fkey}`}
                                                disabled={!f.value}
                                                onClick={() => rejectField(fkey)}
                                                className="h-8 px-2 border-rose-500/30 bg-rose-500/10 hover:bg-rose-500/20 text-rose-100"
                                            >
                                                <XCircle className="h-3.5 w-3.5" />
                                            </Button>
                                        </div>
                                    </div>
                                </div>
                            );
                        })}
                        <div className="flex items-center justify-between pt-4">
                            <Button
                                variant="outline"
                                data-testid="confirm-back-btn"
                                onClick={() => setStep("name")}
                                className="border-white/10 bg-white/[0.03] text-slate-200"
                            >
                                Start over
                            </Button>
                            <Button
                                data-testid="confirm-submit-btn"
                                disabled={submitting || !name.trim()}
                                onClick={submitConfirm}
                                className="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold gap-2"
                            >
                                {submitting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
                                Confirm & start analysis
                            </Button>
                        </div>
                    </div>
                )}
            </div>

            {/* Edit dialog */}
            <Dialog open={!!editField} onOpenChange={(o) => !o && setEditField(null)}>
                <DialogContent data-testid="edit-dialog" className="bg-[#0B0F19] border-white/10 text-slate-100">
                    <DialogHeader>
                        <DialogTitle>Edit {editField?.key && FIELD_META[editField.key]?.label}</DialogTitle>
                    </DialogHeader>
                    <Input
                        data-testid="edit-dialog-input"
                        value={editField?.value || ""}
                        onChange={(e) => setEditField({ ...editField, value: e.target.value })}
                        className="bg-white/[0.03] border-white/10 text-slate-100"
                        placeholder="Paste the correct URL / value here"
                    />
                    <div className="text-xs text-slate-500">
                        For URLs we'll verify reachability before saving.
                    </div>
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setEditField(null)} className="border-white/10 bg-white/[0.03] text-slate-200">Cancel</Button>
                        <Button data-testid="edit-dialog-save" onClick={saveEdit} className="bg-indigo-500 hover:bg-indigo-400 text-white">Save & confirm</Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            {/* Refine dialog */}
            <Dialog open={!!refineField} onOpenChange={(o) => !o && setRefineField(null)}>
                <DialogContent data-testid="refine-dialog" className="bg-[#0B0F19] border-white/10 text-slate-100 max-w-2xl">
                    <DialogHeader>
                        <DialogTitle>Search again for {refineField && FIELD_META[refineField]?.label}</DialogTitle>
                    </DialogHeader>
                    <Textarea
                        rows={2}
                        placeholder="Optional feedback — e.g. 'not the Japan version' or 'we're in Portland'"
                        value={refineFeedback}
                        onChange={(e) => setRefineFeedback(e.target.value)}
                        className="bg-white/[0.03] border-white/10 text-slate-100"
                    />
                    <Button
                        data-testid="refine-run-btn"
                        onClick={refineWithFeedback}
                        disabled={refineBusy}
                        className="bg-cyan-500/15 border border-cyan-500/40 hover:bg-cyan-500/25 text-cyan-100 gap-2"
                    >
                        {refineBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
                        Re-run search
                    </Button>
                    <div className="max-h-80 overflow-y-auto space-y-2 mt-2">
                        {refineBusy ? (
                            <div className="text-center py-6"><Loader2 className="h-5 w-5 animate-spin mx-auto text-slate-400" /></div>
                        ) : refineOptions.length === 0 ? (
                            <div className="text-center py-6 text-sm text-slate-500">No results — try Edit to paste manually.</div>
                        ) : refineOptions.map((o, i) => (
                            <button
                                key={i}
                                data-testid={`refine-option-${i}`}
                                onClick={() => pickRefinedOption(o)}
                                className="w-full text-left rounded-lg border border-white/10 bg-white/[0.03] hover:bg-white/[0.08] p-3"
                            >
                                <div className="text-sm text-slate-100">{o.title}</div>
                                <div className="text-xs text-cyan-300 break-all">{o.url}</div>
                                {o.snippet && <div className="text-xs text-slate-500 mt-1">{o.snippet.slice(0,140)}</div>}
                            </button>
                        ))}
                    </div>
                </DialogContent>
            </Dialog>
        </div>
    );
}
