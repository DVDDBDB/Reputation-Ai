import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useApp } from "@/lib/store";
import api from "@/lib/api";
import { toast } from "sonner";
import { Toaster } from "@/components/ui/sonner";
import {
    Sparkles,
    Loader2,
    Search,
    Check,
    Pencil,
    X,
    Globe,
    Phone,
    MapPin,
    Instagram,
    Facebook,
    Linkedin,
    ArrowRight,
    RefreshCw,
    Info,
    ShieldCheck,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";

const PROV_STYLES = {
    "Publicly Discovered Data":
        "bg-emerald-500/15 border-emerald-500/30 text-emerald-200",
    "Live Connected Data":
        "bg-cyan-500/15 border-cyan-500/30 text-cyan-200",
    "AI Analysis": "bg-indigo-500/15 border-indigo-500/30 text-indigo-200",
    "AI Recommendation":
        "bg-indigo-500/15 border-indigo-500/30 text-indigo-200",
    "Awaiting Approval":
        "bg-amber-500/15 border-amber-500/30 text-amber-200",
    "Successfully Updated":
        "bg-emerald-500/15 border-emerald-500/30 text-emerald-200",
    Missing: "bg-white/[0.04] border-white/10 text-slate-500",
};

function ProvenanceBadge({ value, testid }) {
    const label = value || "AI Analysis";
    const cls = PROV_STYLES[label] || PROV_STYLES["AI Analysis"];
    return (
        <span
            data-testid={testid}
            className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-mono uppercase tracking-widest ${cls}`}
        >
            <Info className="h-2.5 w-2.5" />
            {label}
        </span>
    );
}

const FIELDS = [
    { key: "name", label: "Business name", icon: Sparkles, textarea: false },
    { key: "category", label: "Category / industry", icon: Sparkles },
    { key: "website", label: "Website", icon: Globe },
    { key: "phone", label: "Phone", icon: Phone },
    { key: "address", label: "Address", icon: MapPin },
    { key: "hours", label: "Opening hours", icon: Sparkles, textarea: true },
    { key: "description", label: "Description", icon: Sparkles, textarea: true },
    { key: "instagram", label: "Instagram", icon: Instagram },
    { key: "facebook", label: "Facebook", icon: Facebook },
    { key: "linkedin", label: "LinkedIn", icon: Linkedin },
];

export default function Onboarding() {
    const { loadBusinesses, switchBusiness, user } = useApp();
    const nav = useNavigate();
    const [step, setStep] = useState("enter"); // enter | matches | confirm | running
    const [query, setQuery] = useState("");
    const [searching, setSearching] = useState(false);
    const [matches, setMatches] = useState([]);
    const [selected, setSelected] = useState(null);
    const [confirming, setConfirming] = useState(false);
    const [editing, setEditing] = useState({});

    const search = async () => {
        if (!query.trim()) return;
        setSearching(true);
        try {
            const { matches: m } = await api.onboardingDiscover(query.trim());
            setMatches(m || []);
            setStep("matches");
        } catch (e) {
            toast.error("Discovery failed — try a different name.");
        } finally {
            setSearching(false);
        }
    };

    const pick = (m) => {
        setSelected(m);
        setEditing({});
        setStep("confirm");
    };

    const wrongMatch = () => {
        setSelected(null);
        setStep("enter");
    };

    const confirmAll = async () => {
        if (!selected) return;
        setConfirming(true);
        setStep("running");
        try {
            const merged = { ...selected, ...editing };
            const payload = {
                name: merged.name,
                category: merged.category,
                website: merged.website || null,
                phone: merged.phone || null,
                address: merged.address || null,
                description: merged.description || null,
                hours: merged.hours || null,
                instagram: merged.instagram || null,
                facebook: merged.facebook || null,
                linkedin: merged.linkedin || null,
                logo_url: merged.logo_url || null,
                provenance: selected.provenance || {},
                run_audit: true,
            };
            const { business } = await api.onboardingConfirm(payload);
            toast.success("Company created + audit running.");
            await loadBusinesses();
            switchBusiness(business.id);
            nav(`/audit?just_onboarded=1`);
        } catch (e) {
            toast.error("Onboarding failed. Please retry.");
            setStep("confirm");
        } finally {
            setConfirming(false);
        }
    };

    return (
        <div className="min-h-screen grain flex flex-col">
            <div className="border-b border-white/5 bg-[#0B0F19]/80 backdrop-blur-xl">
                <div className="max-w-5xl mx-auto px-8 py-4 flex items-center justify-between">
                    <div className="flex items-center gap-2">
                        <div className="h-8 w-8 rounded-lg bg-gradient-to-br from-indigo-500 via-cyan-400 to-emerald-400 flex items-center justify-center text-slate-950 font-black">
                            L
                        </div>
                        <div>
                            <div className="font-extrabold text-slate-100 leading-none">
                                LocalLift
                            </div>
                            <div className="label-eyebrow mt-1">
                                AI Onboarding
                            </div>
                        </div>
                    </div>
                    <div className="text-xs text-slate-400">
                        {user?.email}
                    </div>
                </div>
            </div>

            <div className="flex-1 max-w-4xl mx-auto w-full px-8 py-12">
                {step === "enter" && (
                    <div className="fade-in" data-testid="onboarding-enter">
                        <div className="label-eyebrow text-indigo-300">
                            Step 1 · Company details
                        </div>
                        <h1 className="mt-2 text-4xl font-extrabold text-slate-50 tracking-tight">
                            What's your business called?
                        </h1>
                        <p className="mt-2 text-sm text-slate-400 max-w-xl">
                            The AI will look up your website, Google Business
                            Profile, socials, hours, and category. You'll get
                            to review everything before anything is saved.
                        </p>
                        <div className="mt-8 flex items-center gap-3 max-w-2xl">
                            <Input
                                data-testid="onboarding-name-input"
                                value={query}
                                onChange={(e) => setQuery(e.target.value)}
                                placeholder="e.g. Blue Bottle Coffee, Riverside Yoga, Bright Smile Dental…"
                                onKeyDown={(e) => {
                                    if (e.key === "Enter") search();
                                }}
                                className="bg-white/[0.03] border-white/10 text-slate-100 h-12 text-base"
                            />
                            <Button
                                onClick={search}
                                disabled={searching || !query.trim()}
                                data-testid="onboarding-search-button"
                                className="bg-indigo-500 hover:bg-indigo-400 text-white h-12 gap-2 px-5"
                            >
                                {searching ? (
                                    <Loader2 className="h-4 w-4 animate-spin" />
                                ) : (
                                    <Search className="h-4 w-4" />
                                )}
                                Discover
                            </Button>
                        </div>
                        <div className="mt-8 rounded-xl bg-white/[0.02] border border-white/5 p-4 text-xs text-slate-400 max-w-xl leading-relaxed">
                            <div className="flex items-center gap-2 text-slate-300 font-semibold mb-1.5">
                                <ShieldCheck className="h-3.5 w-3.5" /> Honesty rule
                            </div>
                            Every discovered field carries a provenance label —{" "}
                            <span className="text-emerald-300">
                                Publicly Discovered Data
                            </span>{" "}
                            when we could verify it,{" "}
                            <span className="text-indigo-300">AI Analysis</span>{" "}
                            when we estimated. Nothing is saved until you confirm.
                        </div>
                    </div>
                )}

                {step === "matches" && (
                    <div className="fade-in" data-testid="onboarding-matches">
                        <div className="flex items-center justify-between">
                            <div>
                                <div className="label-eyebrow text-indigo-300">
                                    Step 2 · Pick your business
                                </div>
                                <h1 className="mt-2 text-3xl font-extrabold text-slate-50 tracking-tight">
                                    {matches.length} possible match
                                    {matches.length === 1 ? "" : "es"} for “
                                    {query}”
                                </h1>
                            </div>
                            <Button
                                variant="outline"
                                onClick={() => setStep("enter")}
                                data-testid="onboarding-search-again-button"
                                className="border-white/10 bg-white/[0.03] hover:bg-white/[0.08] gap-1.5"
                            >
                                <RefreshCw className="h-4 w-4" /> Search again
                            </Button>
                        </div>
                        <div className="mt-6 grid grid-cols-1 md:grid-cols-2 gap-4">
                            {matches.map((m, i) => (
                                <button
                                    key={i}
                                    onClick={() => pick(m)}
                                    data-testid={`onboarding-match-${i}`}
                                    className="surface rounded-2xl p-5 text-left hover:ring-1 hover:ring-indigo-500/40 transition-all"
                                >
                                    <div className="flex items-center gap-2 mb-2">
                                        <div className="text-base font-bold text-slate-100">
                                            {m.name}
                                        </div>
                                        {typeof m.confidence === "number" && (
                                            <Badge className="ml-auto bg-white/[0.05] border border-white/10 text-slate-300">
                                                {Math.round(m.confidence * 100)}% match
                                            </Badge>
                                        )}
                                    </div>
                                    {m.hint && (
                                        <div className="text-xs text-slate-400 mb-2">
                                            {m.hint}
                                        </div>
                                    )}
                                    <div className="space-y-1 text-xs">
                                        {m.website && (
                                            <div className="flex items-center gap-2 text-slate-300">
                                                <Globe className="h-3 w-3 text-slate-500" />
                                                <span className="truncate">
                                                    {m.website}
                                                </span>
                                                <ProvenanceBadge
                                                    value={
                                                        m.provenance?.website
                                                    }
                                                />
                                            </div>
                                        )}
                                        {m.address && (
                                            <div className="flex items-center gap-2 text-slate-300">
                                                <MapPin className="h-3 w-3 text-slate-500" />
                                                {m.address}
                                            </div>
                                        )}
                                        {m.category && (
                                            <div className="text-slate-400">
                                                {m.category}
                                            </div>
                                        )}
                                    </div>
                                </button>
                            ))}
                        </div>
                    </div>
                )}

                {step === "confirm" && selected && (
                    <div className="fade-in" data-testid="onboarding-confirm">
                        <div className="flex items-center justify-between mb-6">
                            <div>
                                <div className="label-eyebrow text-indigo-300">
                                    Step 3 · Confirm every field
                                </div>
                                <h1 className="mt-2 text-3xl font-extrabold text-slate-50 tracking-tight">
                                    Review before we save
                                </h1>
                                <p className="mt-1 text-sm text-slate-400">
                                    Nothing is saved yet. Edit anything that's
                                    wrong or missing.
                                </p>
                            </div>
                            <div className="flex items-center gap-2">
                                <Button
                                    variant="outline"
                                    onClick={wrongMatch}
                                    data-testid="onboarding-wrong-match-button"
                                    className="border-rose-500/30 bg-rose-500/10 text-rose-200 hover:bg-rose-500/20 gap-1.5"
                                >
                                    <X className="h-4 w-4" /> Wrong business
                                </Button>
                                <Button
                                    variant="outline"
                                    onClick={() => setStep("matches")}
                                    data-testid="onboarding-back-to-matches"
                                    className="border-white/10 bg-white/[0.03] gap-1.5"
                                >
                                    <RefreshCw className="h-4 w-4" /> Change match
                                </Button>
                                <Button
                                    variant="outline"
                                    onClick={() => {
                                        setSelected(null);
                                        setMatches([]);
                                        setStep("enter");
                                    }}
                                    data-testid="onboarding-search-again-button"
                                    className="border-white/10 bg-white/[0.03] gap-1.5"
                                >
                                    <RefreshCw className="h-4 w-4" /> Search again
                                </Button>
                            </div>
                        </div>

                        <div className="space-y-3">
                            {FIELDS.map((f) => {
                                const current =
                                    editing[f.key] !== undefined
                                        ? editing[f.key]
                                        : selected[f.key] || "";
                                const prov =
                                    selected.provenance?.[f.key] ||
                                    (current ? "AI Analysis" : "Missing");
                                const Icon = f.icon;
                                return (
                                    <div
                                        key={f.key}
                                        data-testid={`onboarding-field-${f.key}`}
                                        className="surface rounded-2xl p-4"
                                    >
                                        <div className="flex items-center justify-between mb-1.5">
                                            <div className="flex items-center gap-2 text-xs font-semibold text-slate-300">
                                                <Icon className="h-3.5 w-3.5 text-slate-500" />
                                                {f.label}
                                            </div>
                                            <ProvenanceBadge
                                                value={prov}
                                                testid={`onboarding-provenance-${f.key}`}
                                            />
                                        </div>
                                        {f.textarea ? (
                                            <Textarea
                                                data-testid={`onboarding-input-${f.key}`}
                                                rows={2}
                                                value={current}
                                                onChange={(e) =>
                                                    setEditing({
                                                        ...editing,
                                                        [f.key]:
                                                            e.target.value,
                                                    })
                                                }
                                                placeholder="—"
                                                className="bg-white/[0.03] border-white/10 text-slate-100 text-sm"
                                            />
                                        ) : (
                                            <Input
                                                data-testid={`onboarding-input-${f.key}`}
                                                value={current}
                                                onChange={(e) =>
                                                    setEditing({
                                                        ...editing,
                                                        [f.key]:
                                                            e.target.value,
                                                    })
                                                }
                                                placeholder="—"
                                                className="bg-white/[0.03] border-white/10 text-slate-100 text-sm"
                                            />
                                        )}
                                    </div>
                                );
                            })}
                        </div>

                        <div className="mt-8 flex items-center justify-between">
                            <div className="text-xs text-slate-500">
                                Only fields you're happy with get saved.
                                Anything left blank stays blank.
                            </div>
                            <Button
                                onClick={confirmAll}
                                disabled={confirming}
                                data-testid="onboarding-confirm-button"
                                className="bg-indigo-500 hover:bg-indigo-400 text-white gap-2 h-11 px-5"
                            >
                                {confirming ? (
                                    <Loader2 className="h-4 w-4 animate-spin" />
                                ) : (
                                    <Check className="h-4 w-4" />
                                )}
                                Confirm & run AI audit
                            </Button>
                        </div>
                    </div>
                )}

                {step === "running" && (
                    <div
                        className="fade-in text-center py-24"
                        data-testid="onboarding-running"
                    >
                        <div className="mx-auto h-14 w-14 rounded-2xl bg-indigo-500/15 border border-indigo-500/30 flex items-center justify-center">
                            <Sparkles className="h-6 w-6 text-indigo-300 animate-pulse" />
                        </div>
                        <h2 className="mt-6 text-2xl font-bold text-slate-100">
                            Running the initial AI audit…
                        </h2>
                        <p className="mt-2 text-sm text-slate-400">
                            Scoring your website, socials, and AI-search
                            readiness. This takes ~20 seconds.
                        </p>
                        <div className="mt-6 flex items-center justify-center">
                            <Loader2 className="h-6 w-6 animate-spin text-indigo-400" />
                        </div>
                    </div>
                )}
            </div>
            <Toaster richColors closeButton position="top-right" />
        </div>
    );
}
