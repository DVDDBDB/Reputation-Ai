import React from "react";
import "@/App.css";
import {
    BrowserRouter,
    Routes,
    Route,
    Navigate,
    useLocation,
} from "react-router-dom";
import { AppProvider, useApp } from "@/lib/store";
import Layout from "@/components/Layout";
import Login from "@/pages/Login";
import AuthCallback from "@/pages/AuthCallback";
import Home from "@/pages/Home";
import AIManager from "@/pages/AIManager";
import Reputation from "@/pages/Reputation";
import Approvals from "@/pages/Approvals";
import Reports from "@/pages/Reports";
import Settings from "@/pages/Settings";
import { Loader2 } from "lucide-react";

function ProtectedShell() {
    const { user, bootstrapping } = useApp();
    if (bootstrapping)
        return (
            <div className="min-h-screen flex items-center justify-center bg-[#090d16]">
                <Loader2 className="h-6 w-6 animate-spin text-indigo-400" />
            </div>
        );
    if (!user) return <Navigate to="/login" replace />;
    return <Layout />;
}

function Router() {
    const loc = useLocation();
    // OAuth callback: fragment-based session_id
    if (loc.hash?.includes("session_id=")) return <AuthCallback />;

    return (
        <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="/" element={<ProtectedShell />}>
                <Route index element={<Navigate to="/dashboard" replace />} />
                <Route path="dashboard" element={<Home />} />
                <Route path="ai-manager" element={<AIManager />} />
                <Route path="reputation" element={<Reputation />} />
                <Route path="approvals" element={<Approvals />} />
                <Route path="reports" element={<Reports />} />
                <Route path="settings" element={<Settings />} />
            </Route>
            <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
    );
}

export default function App() {
    return (
        <BrowserRouter>
            <AppProvider>
                <Router />
            </AppProvider>
        </BrowserRouter>
    );
}
