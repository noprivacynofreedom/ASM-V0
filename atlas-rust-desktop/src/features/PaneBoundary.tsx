import { Component, type ReactNode } from 'react';

/** Keeps a crash in one page inside its pane, so the top bar and the chat stay usable. */
export class PaneBoundary extends Component<{ name: string; children: ReactNode }, { error: string | null }> {
  // null means no error. An error can have an empty message, so don't test the text for truth.
  state: { error: string | null } = { error: null };

  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error.message : String(error) };
  }

  render() {
    if (this.state.error === null) return this.props.children;
    return (
      <div role="alert" style={{ padding: 24, color: '#fbbf24' }}>
        <p>The {this.props.name} page could not load. The rest of Atlas still works.</p>
        <p style={{ color: '#a99abf', fontSize: 12 }}>{this.state.error}</p>
      </div>
    );
  }
}
