import {
  BrowserRouter,
  Navigate,
  Outlet,
  Route,
  Routes,
} from "react-router-dom";
import { SignupForm } from "./components/auth/SignupForm";
import { ActivateAccount } from "./components/auth/ActivateAccount";
import { ConfirmationPending } from "./components/auth/ConfirmationPending";
import Login from "./components/auth/Login";
import Dashboard from "./components/dashboard/Dashboard";
import { ApplicationDetails } from "./components/dashboard/menus/ApplicationDetails";
import { Applications } from "./components/dashboard/menus/Applications";
import { Deployments } from "./components/dashboard/menus/Deployments";
import { Projects } from "./components/dashboard/menus/Projects";
import ErrorPage from "./components/dashboard/sections/ErrorPage";
import { AuthProvider } from "./contexts/AuthContext";

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        {/* Public pages */}
        <Route path="/login" element={<Login />} />
        <Route path="/register" element={<SignupForm />} />
        <Route path="/account/confirm" element={<ActivateAccount />} />
        <Route path="/account/pending" element={<ConfirmationPending />} />

        {/* Protected pages: a visitor without a session is sent to /login */}
        <Route
          element={
            <AuthProvider>
              <Outlet />
            </AuthProvider>
          }
        >
          <Route
            path="/"
            element={<Navigate to="/dashboard/projects" replace />}
          />
          <Route element={<Dashboard />}>
            <Route path="/dashboard/projects" element={<Projects />} />
            <Route
              path="/dashboard/projects/:projectId"
              element={<Applications />}
            />
            <Route
              path="/dashboard/projects/:projectId/applications/:applicationId"
              element={<ApplicationDetails />}
            />
            <Route path="/dashboard/deployments" element={<Deployments />} />
          </Route>
          <Route path="*" element={<ErrorPage />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}
