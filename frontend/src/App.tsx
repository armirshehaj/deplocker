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
import { AuthProvider } from "./contexts/AuthContext";
import { MenuContextProvider } from "./contexts/MenuContext";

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
          <Route
            element={
              <MenuContextProvider>
                <Outlet />
              </MenuContextProvider>
            }
          >
            <Route path="/dashboard/:menu" element={<Dashboard />} />
          </Route>
        </Route>
      </Routes>
    </BrowserRouter>
  );
}
