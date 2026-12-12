import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App.jsx";
import "./styles.css";

class WorkspaceErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    console.error("Local AI Workspace UI rendering failed:", error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <main className="workspace-fatal-error" role="alert">
          <div className="workspace-fatal-error-card">
            <div className="eyebrow">LOCAL AI WORKSPACE</div>
            <h1>The workspace UI encountered an error.</h1>
            <p>The app did not silently disappear. Reload the workspace to recover, then report the error details if it happens again.</p>
            <pre>{this.state.error.message || String(this.state.error)}</pre>
            <button type="button" onClick={() => window.location.reload()}>Reload workspace</button>
          </div>
        </main>
      );
    }
    return this.props.children;
  }
}

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <WorkspaceErrorBoundary>
      <App />
    </WorkspaceErrorBoundary>
  </React.StrictMode>
);
