import React, { useEffect, useState } from "react";
import { useApp } from "@/lib/store";
import api from "@/lib/api";
import {
    Loader2,
    Save,
    ShieldCheck,
    Bot,
    Plug,
    Trash2,
    Plus,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import {
    Tabs,
    TabsContent,
    TabsList,
    TabsTrigger,
} from "@/components/ui/tabs";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { toast } from "sonner";

const MODES = ["SUGGEST", "APPROVAL", "AUTOPILOT"];
const MODE_COPY = {
    SUGGEST: "AI drafts silently — you decide whether to use it.",
    APPROVAL: "AI drafts and holds for human approval before publishing.",
    AUTOPILOT: "AI publishes automatically (safety override still applies).",
};

export default function Settings() {
    const { currentBusiness } = useApp();
    const [memory, setMemory] = useState(null);
    const [autonomy, setAutonomy] = useState(null);
    const [loading, setLoading] = useState(true);
    const [saving, setSaving] = useState(false);
    const [integrations, setIntegrations] = useState(null);

    const load = async () => {
        if (!currentBusiness) return;
        setLoading(true);
        try {
            const [{ memory: m }, { autonomy: a }, ints] = await Promise.all([
                api.memory(currentBusiness.id),
                api.autonomy(currentBusiness.id),
                api.integrations(),
            ]);
            setMemory(m);
            setAutonomy(a);
            setIntegrations(ints);
        } catch {
            toast.error("Couldn't load settings.");
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        load();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [currentBusiness?.id]);

    const saveMemory = async () => {
        setSaving(true);
        try {
            await api.updateMemory(currentBusiness.id, {
                brand_voice: memory.brand_voice,
                tone: memory.tone,
                review_response_style: memory.review_response_style,
                approved_claims: memory.approved_claims || [],
                prohibited_claims: memory.prohibited_claims || [],
                services: memory.services || [],
                keywords: memory.keywords || [],
                business_goals: memory.business_goals || [],
            });
            toast.success("AI memory saved.");
        } catch {
            toast.error("Save failed.");
        } finally {
            setSaving(false);
        }
    };

    const updateAutonomy = async (field, value) => {
        try {
            const { autonomy: a } = await api.updateAutonomy(currentBusiness.id, {
                [field]: value,
            });
            setAutonomy(a);
            toast.success(`${field.replaceAll("_", " ")} → ${value}`);
        } catch {
            toast.error("Update failed.");
        }
    };

    if (loading || !memory || !autonomy)
        return (
            <div className="text-center py-16 text-slate-500">
                <Loader2 className="h-6 w-6 animate-spin mx-auto" />
            </div>
        );

    return (
        <div className="max-w-5xl mx-auto space-y-6 fade-in" data-testid="settings-page">
            <div>
                <div className="label-eyebrow text-indigo-300">Settings</div>
                <h1 className="mt-1 text-3xl font-extrabold text-slate-50 tracking-tight">
                    AI Memory, Autonomy &amp; Integrations
                </h1>
            </div>
            <Tabs defaultValue="autonomy" className="w-full">
                <TabsList className="bg-white/[0.03] border border-white/10">
                    <TabsTrigger value="autonomy" data-testid="settings-tab-autonomy">
                        Autonomy
                    </TabsTrigger>
                    <TabsTrigger value="memory" data-testid="settings-tab-memory">
                        AI Memory
                    </TabsTrigger>
                    <TabsTrigger
                        value="integrations"
                        data-testid="settings-tab-integrations"
                    >
                        Integrations
                    </TabsTrigger>
                </TabsList>

                <TabsContent value="autonomy" className="mt-6 space-y-4">
                    {[
                        { k: "review_replies", l: "Review replies" },
                        { k: "complaints", l: "Complaints" },
                        { k: "reports", l: "Reports" },
                        { k: "memory_updates", l: "Memory updates" },
                    ].map((row) => (
                        <div
                            key={row.k}
                            className="surface rounded-2xl p-5 flex items-center justify-between gap-4"
                        >
                            <div className="flex-1">
                                <div className="flex items-center gap-2">
                                    <ShieldCheck className="h-4 w-4 text-slate-500" />
                                    <div className="text-sm font-semibold text-slate-100">
                                        {row.l}
                                    </div>
                                </div>
                                <div className="mt-1 text-xs text-slate-400">
                                    {MODE_COPY[autonomy[row.k]]}
                                </div>
                            </div>
                            <div className="flex items-center gap-1 bg-white/[0.03] border border-white/10 rounded-xl p-1">
                                {MODES.map((m) => (
                                    <button
                                        key={m}
                                        onClick={() => updateAutonomy(row.k, m)}
                                        data-testid={`autonomy-toggle-${row.k}-${m.toLowerCase()}`}
                                        className={`text-[11px] font-semibold px-3 py-1.5 rounded-lg transition-colors ${
                                            autonomy[row.k] === m
                                                ? "bg-indigo-500 text-white"
                                                : "text-slate-400 hover:text-slate-100"
                                        }`}
                                    >
                                        {m}
                                    </button>
                                ))}
                            </div>
                        </div>
                    ))}
                    <div className="surface rounded-2xl p-4 border-l-2 border-l-rose-500/60">
                        <div className="text-xs text-rose-200 flex items-center gap-2">
                            <ShieldCheck className="h-3.5 w-3.5" />
                            <span className="font-semibold">Safety override:</span> reviews
                            containing legal, injury, negligence, fraud, harassment,
                            privacy, or medical content ALWAYS require human approval —
                            regardless of your autonomy settings.
                        </div>
                    </div>
                </TabsContent>

                <TabsContent value="memory" className="mt-6">
                    <div className="surface rounded-2xl p-6 space-y-5">
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                            <div>
                                <Label className="text-xs text-slate-400">Brand voice</Label>
                                <Textarea
                                    data-testid="memory-brand-voice-input"
                                    value={memory.brand_voice || ""}
                                    onChange={(e) =>
                                        setMemory({ ...memory, brand_voice: e.target.value })
                                    }
                                    rows={2}
                                    className="mt-1.5 bg-white/[0.03] border-white/10 text-slate-100"
                                />
                            </div>
                            <div>
                                <Label className="text-xs text-slate-400">Tone</Label>
                                <Input
                                    data-testid="memory-tone-input"
                                    value={memory.tone || ""}
                                    onChange={(e) =>
                                        setMemory({ ...memory, tone: e.target.value })
                                    }
                                    className="mt-1.5 bg-white/[0.03] border-white/10 text-slate-100"
                                />
                            </div>
                        </div>
                        <div>
                            <Label className="text-xs text-slate-400">
                                Review response style
                            </Label>
                            <Textarea
                                data-testid="memory-response-style-input"
                                value={memory.review_response_style || ""}
                                onChange={(e) =>
                                    setMemory({
                                        ...memory,
                                        review_response_style: e.target.value,
                                    })
                                }
                                rows={2}
                                className="mt-1.5 bg-white/[0.03] border-white/10 text-slate-100"
                            />
                        </div>

                        <ClaimsEditor
                            title="Approved claims (facts AI may use in replies)"
                            testid="approved-claims"
                            items={memory.approved_claims || []}
                            onChange={(v) =>
                                setMemory({ ...memory, approved_claims: v })
                            }
                            color="emerald"
                        />

                        <ClaimsEditor
                            title="Prohibited claims (never appear in replies)"
                            testid="prohibited-claims"
                            items={memory.prohibited_claims || []}
                            onChange={(v) =>
                                setMemory({ ...memory, prohibited_claims: v })
                            }
                            color="rose"
                        />

                        <div className="flex justify-end pt-2 border-t border-white/5">
                            <Button
                                onClick={saveMemory}
                                disabled={saving}
                                data-testid="memory-save-button"
                                className="bg-indigo-500 hover:bg-indigo-400 text-white gap-1.5"
                            >
                                {saving ? (
                                    <Loader2 className="h-4 w-4 animate-spin" />
                                ) : (
                                    <Save className="h-4 w-4" />
                                )}
                                Save AI memory
                            </Button>
                        </div>
                    </div>
                </TabsContent>

                <TabsContent value="integrations" className="mt-6 space-y-3">
                    {integrations &&
                        Object.entries(integrations).map(([key, val]) => (
                            <div
                                key={key}
                                data-testid={`integration-row-${key}`}
                                className="surface rounded-2xl p-5 flex items-center justify-between gap-4"
                            >
                                <div className="flex items-center gap-3">
                                    <div className="h-9 w-9 rounded-xl bg-white/5 border border-white/10 flex items-center justify-center">
                                        <Plug className="h-4 w-4 text-slate-400" />
                                    </div>
                                    <div>
                                        <div className="text-sm font-semibold text-slate-100 capitalize">
                                            {key.replaceAll("_", " ")}
                                        </div>
                                        <div className="text-xs text-slate-500">
                                            {val.label ||
                                                (val.connected
                                                    ? "Connected"
                                                    : "Not connected")}
                                        </div>
                                    </div>
                                </div>
                                <Badge
                                    variant="outline"
                                    className={
                                        val.mode === "demo"
                                            ? "border-amber-500/30 bg-amber-500/10 text-amber-200"
                                            : "border-white/10 text-slate-400"
                                    }
                                >
                                    {val.mode === "demo" ? "Demo data" : "Off"}
                                </Badge>
                            </div>
                        ))}
                </TabsContent>
            </Tabs>
        </div>
    );
}

function ClaimsEditor({ title, testid, items, onChange, color }) {
    const [draft, setDraft] = useState("");
    const colors = {
        emerald: "bg-emerald-500/10 border-emerald-500/30 text-emerald-200",
        rose: "bg-rose-500/10 border-rose-500/30 text-rose-200",
    };
    return (
        <div>
            <Label className="text-xs text-slate-400">{title}</Label>
            <div className="mt-2 flex flex-wrap gap-2">
                {items.map((c, i) => (
                    <div
                        key={i}
                        data-testid={`${testid}-item-${i}`}
                        className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-xs ${colors[color]}`}
                    >
                        {c}
                        <button
                            onClick={() =>
                                onChange(items.filter((_, j) => j !== i))
                            }
                            data-testid={`${testid}-remove-${i}`}
                        >
                            <Trash2 className="h-3 w-3 opacity-60 hover:opacity-100" />
                        </button>
                    </div>
                ))}
            </div>
            <div className="mt-2 flex items-center gap-2">
                <Input
                    data-testid={`${testid}-input`}
                    value={draft}
                    onChange={(e) => setDraft(e.target.value)}
                    placeholder="Add another…"
                    className="bg-white/[0.03] border-white/10 text-slate-100 h-9 text-sm"
                    onKeyDown={(e) => {
                        if (e.key === "Enter" && draft.trim()) {
                            e.preventDefault();
                            onChange([...items, draft.trim()]);
                            setDraft("");
                        }
                    }}
                />
                <Button
                    variant="outline"
                    data-testid={`${testid}-add-button`}
                    onClick={() => {
                        if (draft.trim()) {
                            onChange([...items, draft.trim()]);
                            setDraft("");
                        }
                    }}
                    className="border-white/10 bg-white/5 hover:bg-white/10 text-slate-100 gap-1.5 h-9"
                >
                    <Plus className="h-3.5 w-3.5" /> Add
                </Button>
            </div>
        </div>
    );
}
