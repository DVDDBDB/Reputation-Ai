import React, { useEffect, useState } from "react";
import { useApp } from "@/lib/store";
import api from "@/lib/api";
import { useNavigate } from "react-router-dom";
import {
    Star,
    MessageSquare,
    TrendingUp,
    ShieldAlert,
    Inbox,
    Sparkles,
    RefreshCw,
    ArrowRight,
    Loader2,
    Zap,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { toast } from "sonner";
import {
    LineChart,
    Line,
    ResponsiveContainer,
    Tooltip,
    XAxis,
    YAxis,
} from "recharts";

function KpiCard({ testid, label, value, sub, icon: Icon, accent = "indigo" }) {
    const accents = {
        indigo: "from-indigo-500/20 to-indigo-500/5 text-indigo-300",
        emerald: "from-emerald-500/20 to-emerald-500/5 text-emerald-300",
        amber: "from-amber-500/20 to-amber-500/5 text-amber-300",
        cyan: "from-cyan-500/20 to-cyan-500/5 text-cyan-300",
        rose: "from-rose-500/20 to-rose-500/5 text-rose-300",
    };
    return (
        <div
            data-testid={testid}
            className="surface rounded-2xl p-5 relative overflow-hidden group"
        >
            <div
                className={`absolute inset-x-0 top-0 h-24 bg-gradient-to-b ${accents[accent]} opacity-70 pointer-events-none`}
            />
            <div className="relative flex items-start justify-between">
                <div>
                    <div className="label-eyebrow">{label}</div>
                    <div className="mt-3 text-3xl font-extrabold text-slate-50 tracking-tight">
                        {value}
                    </div>
                    {sub && (
                        <div className="mt-1 text-xs text-slate-400">{sub}</div>
                    )}
                </div>
                <div
                    className={`h-9 w-9 rounded-xl bg-white/5 flex items-center justify-center ${accents[accent].split(" ").pop()}`}
                >
                    <Icon className="h-4 w-4" />
                </div>
            </div>
        </div>
    );
}

export default function Home() {
    const { currentBusiness } = useApp();
    const nav = useNavigate();
    const [briefing, setBriefing] = useState(null);
    const [kpis, setKpis] = useState([]);
    const [openComplaints, setOpenComplaints] = useState(0);
    const [pendingApprovals, setPendingApprovals] = useState(0);
    const [loading, setLoading] = useState(true);
    const [regen, setRegen] = useState(false);

    const load = async () => {
        if (!currentBusiness) return;
        setLoading(true);
        try {
            const [{ briefing: b }, { kpis: k, open_complaints }, { approvals }] =
                await Promise.all([
                    api.briefing(currentBusiness.id),
                    api.kpis(currentBusiness.id),
                    api.approvals(currentBusiness.id, "pending"),
                ]);
            setBriefing(b);
            setKpis(k || []);
            setOpenComplaints(open_complaints || 0);
            setPendingApprovals(approvals?.length || 0);
        } catch (e) {
            toast.error("Couldn't load your dashboard.");
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        load();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [currentBusiness?.id]);

    const regenBriefing = async () => {
        setRegen(true);
        try {
            const { briefing: b } = await api.regenBriefing(currentBusiness.id);
            setBriefing(b);
            toast.success("Fresh briefing generated.");
        } catch {
            toast.error("Regeneration failed.");
        } finally {
            setRegen(false);
        }
    };

    const latest = kpis[kpis.length - 1] || {};
    const prev = kpis[kpis.length - 2] || {};
    const ratingDelta = ((latest.rating || 0) - (prev.rating || 0)).toFixed(2);
    const sentimentPct = Math.round(((latest.sentiment_score || 0) + 1) * 50);

    return (
        <div className="max-w-7xl mx-auto space-y-8 fade-in" data-testid="home-page">
            <div className="flex items-end justify-between gap-6">
                <div>
                    <div className="label-eyebrow text-indigo-300">
                        Daily briefing · {new Date().toLocaleDateString(undefined, {
                            weekday: "long",
                            month: "short",
                            day: "numeric",
                        })}
                    </div>
                    <h1 className="mt-2 text-4xl font-extrabold text-slate-50 tracking-tight">
                        Good morning
                        {currentBusiness ? ` — ${currentBusiness.name}` : ""}
                    </h1>
                    <p className="mt-2 text-sm text-slate-400 max-w-2xl">
                        Here's what happened, why it matters, and what to do next.
                    </p>
                </div>
                <Button
                    data-testid="briefing-regenerate-button"
                    onClick={regenBriefing}
                    disabled={regen}
                    variant="outline"
                    className="border-white/10 bg-white/[0.03] hover:bg-white/[0.08] text-slate-200 gap-2"
                >
                    {regen ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                        <RefreshCw className="h-4 w-4" />
                    )}
                    Regenerate briefing
                </Button>
            </div>

            {/* KPI grid */}
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
                <KpiCard
                    testid="kpi-card-rating"
                    label="Rating"
                    value={latest.rating?.toFixed?.(2) || "—"}
                    sub={`Δ ${ratingDelta} week over week`}
                    icon={Star}
                    accent={ratingDelta >= 0 ? "emerald" : "rose"}
                />
                <KpiCard
                    testid="kpi-card-reviews"
                    label="Reviews this week"
                    value={latest.review_count || 0}
                    sub={`${kpis.reduce((a, k) => a + (k.review_count || 0), 0)} in 10 weeks`}
                    icon={MessageSquare}
                    accent="indigo"
                />
                <KpiCard
                    testid="kpi-card-sentiment"
                    label="Sentiment"
                    value={`${sentimentPct}%`}
                    sub="Positive momentum"
                    icon={TrendingUp}
                    accent="cyan"
                />
                <KpiCard
                    testid="kpi-card-visibility"
                    label="Visibility score"
                    value={latest.visibility_score || 0}
                    sub="Google local ranking proxy"
                    icon={Zap}
                    accent="amber"
                />
                <KpiCard
                    testid="kpi-card-complaints"
                    label="Open complaints"
                    value={openComplaints}
                    sub={`${pendingApprovals} approvals pending`}
                    icon={ShieldAlert}
                    accent={openComplaints > 0 ? "rose" : "emerald"}
                />
            </div>

            {/* Briefing + chart */}
            <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
                <div
                    data-testid="ai-briefing-card"
                    className="lg:col-span-2 surface rounded-2xl p-6"
                >
                    {loading || !briefing ? (
                        <div className="h-40 flex items-center justify-center text-slate-500 gap-2">
                            <Loader2 className="h-4 w-4 animate-spin" /> Preparing
                            your briefing…
                        </div>
                    ) : (
                        <>
                            <div className="flex items-start gap-3">
                                <div className="h-10 w-10 rounded-xl bg-indigo-500/15 border border-indigo-500/30 flex items-center justify-center">
                                    <Sparkles className="h-5 w-5 text-indigo-300" />
                                </div>
                                <div className="flex-1">
                                    <div className="label-eyebrow text-indigo-300">
                                        AI Manager · What happened?
                                    </div>
                                    <h2
                                        data-testid="briefing-headline"
                                        className="mt-1 text-xl font-bold text-slate-50 tracking-tight"
                                    >
                                        {briefing.headline}
                                    </h2>
                                    <p
                                        data-testid="briefing-narrative"
                                        className="mt-2 text-sm text-slate-300 leading-relaxed"
                                    >
                                        {briefing.narrative}
                                    </p>
                                </div>
                            </div>

                            {briefing.highlights?.length > 0 && (
                                <div className="mt-5 grid grid-cols-1 sm:grid-cols-3 gap-3">
                                    {briefing.highlights.slice(0, 3).map((h, i) => (
                                        <div
                                            key={i}
                                            data-testid={`briefing-highlight-${i}`}
                                            className="rounded-xl bg-white/[0.03] border border-white/5 p-3 text-xs text-slate-300"
                                        >
                                            {h}
                                        </div>
                                    ))}
                                </div>
                            )}

                            <div className="mt-6">
                                <div className="label-eyebrow text-indigo-300 mb-3">
                                    What should I do?
                                </div>
                                <div className="space-y-3">
                                    {(briefing.recommendations || []).map((r, i) => (
                                        <RecCard key={i} rec={r} idx={i} nav={nav} />
                                    ))}
                                </div>
                            </div>
                        </>
                    )}
                </div>

                <div className="surface rounded-2xl p-5">
                    <div className="label-eyebrow text-cyan-300 mb-2">
                        Rating trend · 10 weeks
                    </div>
                    <div className="h-40">
                        <ResponsiveContainer width="100%" height="100%">
                            <LineChart
                                data={kpis.map((k) => ({
                                    ...k,
                                    label: k.week_start.slice(5),
                                }))}
                            >
                                <XAxis
                                    dataKey="label"
                                    stroke="#475569"
                                    fontSize={10}
                                    tickLine={false}
                                    axisLine={false}
                                />
                                <YAxis
                                    domain={[3.5, 5]}
                                    stroke="#475569"
                                    fontSize={10}
                                    tickLine={false}
                                    axisLine={false}
                                />
                                <Tooltip
                                    contentStyle={{
                                        background: "#0b0f19",
                                        border: "1px solid rgba(255,255,255,0.08)",
                                        borderRadius: 10,
                                        color: "#e2e8f0",
                                        fontSize: 12,
                                    }}
                                />
                                <Line
                                    type="monotone"
                                    dataKey="rating"
                                    stroke="#6366F1"
                                    strokeWidth={2}
                                    dot={{ r: 3, fill: "#6366F1" }}
                                />
                            </LineChart>
                        </ResponsiveContainer>
                    </div>
                    <div className="mt-4 space-y-2">
                        <div className="flex items-center justify-between text-xs text-slate-400">
                            <span>Positive review share</span>
                            <span className="text-emerald-300 font-mono">
                                {sentimentPct}%
                            </span>
                        </div>
                        <div className="h-1.5 rounded-full bg-white/[0.05] overflow-hidden">
                            <div
                                className="h-full bg-gradient-to-r from-emerald-500 to-cyan-400"
                                style={{ width: `${sentimentPct}%` }}
                            />
                        </div>
                    </div>
                    <div className="mt-4 pt-4 border-t border-white/5 grid grid-cols-2 gap-2 text-xs">
                        <button
                            onClick={() => nav("/approvals")}
                            data-testid="quick-approvals"
                            className="rounded-xl bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/20 text-amber-200 font-semibold py-2 flex items-center justify-center gap-1.5"
                        >
                            <Inbox className="h-3.5 w-3.5" /> {pendingApprovals} pending
                        </button>
                        <button
                            onClick={() => nav("/reputation")}
                            data-testid="quick-reputation"
                            className="rounded-xl bg-indigo-500/10 hover:bg-indigo-500/20 border border-indigo-500/20 text-indigo-200 font-semibold py-2 flex items-center justify-center gap-1.5"
                        >
                            <Star className="h-3.5 w-3.5" /> Review inbox
                        </button>
                    </div>
                </div>
            </div>
        </div>
    );
}

function RecCard({ rec, idx, nav }) {
    const actionMap = {
        approve: {
            label: rec.action_label || "Open Approvals",
            testid: `briefing-action-approve-${idx}`,
            onClick: () => nav("/approvals"),
            className:
                "bg-amber-500/15 hover:bg-amber-500/25 border-amber-500/30 text-amber-200",
        },
        ask_ai: {
            label: rec.action_label || "Ask AI",
            testid: `briefing-action-ask-${idx}`,
            onClick: () => nav("/ai-manager"),
            className:
                "bg-indigo-500/15 hover:bg-indigo-500/25 border-indigo-500/30 text-indigo-200",
        },
        do_it: {
            label: rec.action_label || "Do it",
            testid: `briefing-action-do-${idx}`,
            onClick: () => nav("/reputation"),
            className:
                "bg-emerald-500/15 hover:bg-emerald-500/25 border-emerald-500/30 text-emerald-200",
        },
    };
    const cfg = actionMap[rec.action_kind] || actionMap.ask_ai;
    return (
        <div
            data-testid={`briefing-recommendation-${idx}`}
            className="rounded-xl bg-white/[0.02] border border-white/5 p-4 flex items-start justify-between gap-4"
        >
            <div>
                <div className="text-sm font-semibold text-slate-100">
                    {rec.title}
                </div>
                <div className="mt-1 text-xs text-slate-400 leading-relaxed">
                    {rec.body}
                </div>
            </div>
            <button
                onClick={cfg.onClick}
                data-testid={cfg.testid}
                className={`shrink-0 rounded-xl border px-3 py-1.5 text-xs font-semibold flex items-center gap-1.5 transition-colors ${cfg.className}`}
            >
                {cfg.label}
                <ArrowRight className="h-3 w-3" />
            </button>
        </div>
    );
}
