import React from "react";
import { NavLink, useLocation, Outlet, useNavigate } from "react-router-dom";
import { useApp } from "@/lib/store";
import {
    LayoutDashboard,
    Bot,
    Star,
    Inbox,
    MessageCircle,
    BarChart3,
    Settings as SettingsIcon,
    ChevronDown,
    LogOut,
    MapPin,
    ShieldCheck,
    Gauge,
    Globe,
    Plus,
    Building2,
    Radar,
} from "lucide-react";
import CommandBar from "@/components/CommandBar";
import {
    DropdownMenu,
    DropdownMenuTrigger,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Toaster } from "@/components/ui/sonner";

const NAV = [
    { path: "/dashboard", label: "Home", icon: LayoutDashboard, testid: "nav-item-home", flag: null },
    { path: "/presence", label: "Presence Analysis", icon: Radar, testid: "nav-item-presence", flag: null },
    { path: "/ai-manager", label: "AI Manager", icon: Bot, testid: "nav-item-ai-manager", flag: "ai_manager" },
    { path: "/audit", label: "Audit", icon: Gauge, testid: "nav-item-audit", flag: "audit" },
    { path: "/seo", label: "SEO & Visibility", icon: Globe, testid: "nav-item-seo", flag: null },
    { path: "/reputation", label: "Reputation", icon: Star, testid: "nav-item-reputation", flag: "reputation" },
    { path: "/inbox", label: "Inbox", icon: MessageCircle, testid: "nav-item-inbox", flag: null },
    { path: "/approvals", label: "Approvals", icon: Inbox, testid: "nav-item-approvals", flag: "approvals" },
    { path: "/reports", label: "Reports", icon: BarChart3, testid: "nav-item-reports", flag: "reports" },
    { path: "/company-profile", label: "Company Profile", icon: Building2, testid: "nav-item-company-profile", flag: null },
    { path: "/settings", label: "Settings", icon: SettingsIcon, testid: "nav-item-settings", flag: null },
];

export default function Layout() {
    const {
        user,
        businesses,
        currentBusiness,
        currentLocationId,
        switchBusiness,
        switchLocation,
        logout,
        featureFlags,
    } = useApp();
    const loc = useLocation();
    const nav = useNavigate();

    if (!user) return null;
    const visibleNav = NAV.filter(
        (n) => !n.flag || featureFlags?.[n.flag] !== false,
    );
    const initials = (user.name || user.email || "?")
        .split(" ")
        .map((s) => s[0])
        .join("")
        .slice(0, 2)
        .toUpperCase();

    return (
        <div className="min-h-screen grain">
            {/* Sidebar */}
            <aside
                data-testid="app-sidebar"
                className="fixed inset-y-0 left-0 w-64 z-40 border-r border-white/5 bg-[#0B0F19]/95 backdrop-blur-xl flex flex-col justify-between p-4"
            >
                <div>
                    <div className="flex items-center gap-2 px-2 py-3">
                        <div className="h-9 w-9 rounded-xl bg-gradient-to-br from-indigo-500 via-cyan-400 to-emerald-400 flex items-center justify-center text-slate-950 font-black text-lg">
                            L
                        </div>
                        <div>
                            <div className="font-extrabold tracking-tight text-slate-100 text-lg leading-none">
                                LocalLift
                            </div>
                            <div className="label-eyebrow mt-1">AI Marketing Manager</div>
                        </div>
                    </div>
                    <nav className="mt-6 flex flex-col gap-1">
                        {visibleNav.map((n) => {
                            const active = loc.pathname.startsWith(n.path);
                            const Icon = n.icon;
                            return (
                                <NavLink
                                    key={n.path}
                                    to={n.path}
                                    data-testid={n.testid}
                                    className={`group flex items-center gap-3 rounded-xl px-3 py-2.5 text-sm font-medium transition-colors ${
                                        active
                                            ? "bg-indigo-500/15 text-indigo-100 ring-1 ring-inset ring-indigo-500/30"
                                            : "text-slate-400 hover:text-slate-100 hover:bg-white/[0.04]"
                                    }`}
                                >
                                    <Icon
                                        className={`h-4 w-4 ${
                                            active
                                                ? "text-indigo-300"
                                                : "text-slate-500 group-hover:text-slate-300"
                                        }`}
                                    />
                                    {n.label}
                                </NavLink>
                            );
                        })}
                    </nav>
                </div>
                <div className="border-t border-white/5 pt-4">
                    <div className="flex items-center gap-3 px-2 pb-2">
                        <Avatar className="h-8 w-8">
                            {user.picture && <AvatarImage src={user.picture} />}
                            <AvatarFallback className="bg-indigo-500/20 text-indigo-100 text-xs font-semibold">
                                {initials}
                            </AvatarFallback>
                        </Avatar>
                        <div className="min-w-0 flex-1">
                            <div className="text-xs font-semibold text-slate-200 truncate">
                                {user.name}
                            </div>
                            <div className="text-[11px] text-slate-500 truncate">
                                {user.email}
                            </div>
                        </div>
                        <button
                            onClick={logout}
                            data-testid="logout-button"
                            className="text-slate-500 hover:text-rose-300 transition-colors"
                            title="Sign out"
                        >
                            <LogOut className="h-4 w-4" />
                        </button>
                    </div>
                </div>
            </aside>

            {/* Top bar */}
            <header
                data-testid="app-topbar"
                className="ml-64 sticky top-0 z-30 h-16 border-b border-white/5 bg-[#0B0F19]/85 backdrop-blur-xl px-6 flex items-center justify-between"
            >
                <div className="flex items-center gap-3">
                    <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                            <button
                                data-testid="tenant-switcher-dropdown"
                                className="flex items-center gap-2 rounded-xl bg-white/[0.03] hover:bg-white/[0.06] border border-white/10 px-3 py-1.5 text-sm text-slate-100 transition-colors"
                            >
                                <span className="h-2 w-2 rounded-full bg-emerald-400" />
                                <span className="font-semibold">
                                    {currentBusiness?.name || "Select business"}
                                </span>
                                <ChevronDown className="h-4 w-4 text-slate-400" />
                            </button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="start" className="w-64">
                            <DropdownMenuLabel>Your businesses</DropdownMenuLabel>
                            <DropdownMenuSeparator />
                            {businesses.map((b) => (
                                <DropdownMenuItem
                                    key={b.id}
                                    onClick={() => switchBusiness(b.id)}
                                    data-testid={`tenant-option-${b.id}`}
                                    className={
                                        currentBusiness?.id === b.id
                                            ? "bg-indigo-500/10"
                                            : ""
                                    }
                                >
                                    <div className="flex flex-col">
                                        <span className="text-sm font-medium">
                                            {b.name}
                                        </span>
                                        <span className="text-[11px] text-slate-500">
                                            {b.category}
                                        </span>
                                    </div>
                                </DropdownMenuItem>
                            ))}
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                                onClick={() => nav("/onboarding")}
                                data-testid="add-company-button"
                                className="text-indigo-300 focus:text-indigo-200"
                            >
                                <Plus className="h-4 w-4 mr-1.5" /> Add company
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>

                    <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                            <button
                                data-testid="location-switcher-select"
                                className="flex items-center gap-2 rounded-xl bg-white/[0.03] hover:bg-white/[0.06] border border-white/10 px-3 py-1.5 text-sm text-slate-300 transition-colors"
                            >
                                <MapPin className="h-3.5 w-3.5 text-slate-500" />
                                <span className="text-sm">
                                    {currentLocationId
                                        ? currentBusiness?.locations?.find(
                                              (l) => l.id === currentLocationId,
                                          )?.name || "Location"
                                        : "All locations"}
                                </span>
                                <ChevronDown className="h-4 w-4 text-slate-500" />
                            </button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="start">
                            <DropdownMenuItem
                                onClick={() => switchLocation(null)}
                                data-testid="location-option-all"
                            >
                                All locations
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            {currentBusiness?.locations?.map((l) => (
                                <DropdownMenuItem
                                    key={l.id}
                                    onClick={() => switchLocation(l.id)}
                                    data-testid={`location-option-${l.id}`}
                                >
                                    {l.name}
                                </DropdownMenuItem>
                            ))}
                        </DropdownMenuContent>
                    </DropdownMenu>
                </div>

                <div className="flex items-center gap-3">
                    <Badge
                        variant="outline"
                        data-testid="autopilot-status-pill"
                        className="border-amber-500/30 bg-amber-500/10 text-amber-200 gap-1.5"
                    >
                        <ShieldCheck className="h-3 w-3" /> Approval mode
                    </Badge>
                    <Badge
                        variant="outline"
                        data-testid="google-sync-status"
                        className="border-white/10 text-slate-400"
                    >
                        Demo data — Google not connected
                    </Badge>
                </div>
            </header>

            {/* Main */}
            <main
                data-testid="app-main"
                className="ml-64 px-8 py-8 pb-40 min-h-[calc(100vh-4rem)]"
            >
                <Outlet />
            </main>

            {/* Persistent AI command bar (hidden on AI Manager page — replaced by full chat there) */}
            {!loc.pathname.startsWith("/ai-manager") && <CommandBar />}
            <Toaster richColors closeButton position="top-right" />
        </div>
    );
}
