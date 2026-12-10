import { createRoot } from "react-dom/client";
import { TournamentDashboard } from "./TournamentDashboard";
import "./dashboard.css";

const root = document.getElementById("root");
if (!root) throw new Error("Client root is missing");
const token = new URLSearchParams(window.location.hash.slice(1)).get(
  "tournament",
);
createRoot(root).render(<TournamentDashboard token={token} />);
