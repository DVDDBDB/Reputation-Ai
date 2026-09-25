import React, { useEffect, useState } from "react";
import { useApp } from "@/lib/store";
import api from "@/lib/api";
import {
    Loader2,
    Sparkles,
    RefreshCw,
    Send,
    BarChart3,
    LightbulbIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "sonner";

const SECTIONS = [
    { key: "what_happened", label: "What happened?" },
    { key: "why", label: "Why?" },
    { key: "needs_attention", label: "Needs attention" },
    { key: "what_improved", label: "What improved" },
    { key: "what_next", label: "What next?" },
];

export default function Reports() {
    const { currentBusiness } = useApp();
    const [report, setReport] = useState(null);
    const [loading, setLoading] = useState(true);
    const [regen, setRegen] = useState(false);
    const [question, setQuestion] = useState("");
    const [answer, setAnswer] = useState(null);
    const [asking, setAsking] = useState(false);

    const load = async () => {
        if (!currentBusiness) return;
        setLoading(true);
        try {
            const { report: r } = await api.weekly(currentBusiness.id);
            setReport(r);
        } catch {
            toast.error("Couldn't load report.");
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        load();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [currentBusiness?.id]);

    const regenerate = async () => {
        setRegen(true);
        try {
            const { report: r } = await api.genWeekly(currentBusiness.id);
            setReport(r);
            toast.success("Fresh report generated.");
        } catch {
            toast.error("Regeneration failed.");
        } finally {
            setRegen(false);
        }
    };

    const ask = async () => {
        if (!question.trim()) return;
        setAsking(true);
        setAnswer(null);
        try {
            const res = await api.askData(currentBusiness.id, question);
            setAnswer(res.answer);
        } catch {
            toast.error("AI couldn't answer.");
        } finally {
            setAsking(false);
        }
    };

    return (
        <div className="max-w-5xl mx-auto space-y-6 fade-in" data-testid="reports-page">
            <div className="flex items-end justify-between gap-6">
                <div>
                    <div className="label-eyebrow text-cyan-300">Reports</div>
                    <h1 className="mt-1 text-3xl font-extrabold text-slate-50 tracking-tight">
                        Weekly business report
                    </h1>
                    <p className="mt-2 text-sm text-slate-400">
                        Plain-language, grounded in your reviews, KPIs and complaints.
                    </p>
                </div>
                <Button
                    onClick={regenerate}
                    disabled={regen}
                    data-testid="report-regenerate-button"
                    variant="outline"
                    className="border-white/10 bg-white/[0.03] hover:bg-white/[0.08] text-slate-200 gap-2"
                >
                    {regen ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                        <RefreshCw className="h-4 w-4" />
                    )}
                    Regenerate report
                </Button>
            </div>

            {loading ? (
                <div className="text-center py-16 text-slate-500">
                    <Loader2 className="h-6 w-6 animate-spin mx-auto" />
                </div>
            ) : report ? (
                <div className="surface rounded-2xl p-6">
                    <div className="label-eyebrow text-cyan-300 mb-4">
                        Week of {report.week_start}
                    </div>
                    <div className="space-y-5">
                        {SECTIONS.map((s) => (
                            <section
                                key={s.key}
                                data-testid={`report-section-${s.key}`}
                            >
                                <h3 className="text-sm font-bold text-slate-100 tracking-wide uppercase mono">
                                    {s.label}
                                </h3>
                                <p className="mt-2 text-sm text-slate-300 leading-relaxed">
                                    {report[s.key]}
                                </p>
                            </section>
                        ))}
                    </div>
                </div>
            ) : null}

            {/* Ask your data */}
            <div className="surface rounded-2xl p-6" data-testid="ask-data-panel">
                <div className="flex items-center gap-2 mb-3">
                    <div className="h-8 w-8 rounded-xl bg-indigo-500/15 border border-indigo-500/30 flex items-center justify-center">
                        <LightbulbIcon className="h-4 w-4 text-indigo-300" />
                    </div>
                    <div>
                        <div className="label-eyebrow text-indigo-300">
                            Ask your data
                        </div>
                        <h3 className="text-lg font-bold text-slate-100">
                            Grounded Q&amp;A over your own data
                        </h3>
                    </div>
                </div>
                <div className="flex items-start gap-3">
                    <Textarea
                        data-testid="ask-data-input"
                        rows={2}
                        value={question}
                        onChange={(e) => setQuestion(e.target.value)}
                        placeholder="e.g. What were the biggest complaints this month?"
                        onKeyDown={(e) => {
                            if (e.key === "Enter" && !e.shiftKey) {
                                e.preventDefault();
                                ask();
                            }
                        }}
                        className="flex-1 bg-white/[0.02] border-white/5 text-slate-100 placeholder:text-slate-500"
                    />
                    <Button
                        onClick={ask}
                        disabled={asking || !question.trim()}
                        data-testid="ask-data-submit-button"
                        className="bg-indigo-500 hover:bg-indigo-400 text-white gap-1.5"
                    >
                        {asking ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                        ) : (
                            <Sparkles className="h-4 w-4" />
                        )}
                        Ask
                    </Button>
                </div>
                {answer && (
                    <div
                        data-testid="ask-data-answer"
                        className="mt-4 rounded-xl bg-indigo-500/[0.06] border border-indigo-500/20 p-4 text-sm text-slate-200 whitespace-pre-wrap leading-relaxed"
                    >
                        {answer}
                    </div>
                )}
            </div>
        </div>
    );
}
