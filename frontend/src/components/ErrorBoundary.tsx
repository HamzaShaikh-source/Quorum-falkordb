import { Component, type ErrorInfo, type ReactNode } from 'react';
import { devLog } from '../api/devlog';

interface Props {
  children: ReactNode;
  inline?: boolean;
  label?: string;
  onReset?: () => void;
}

interface State {
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    devLog('error', `UI error${this.props.label ? ` (${this.props.label})` : ''}: ${error.message} ${info.componentStack?.split('\n')[1]?.trim() ?? ''}`);
  }

  private reset = () => {
    this.props.onReset?.();
    this.setState({ error: null });
  };

  render() {
    if (!this.state.error) return this.props.children;
    if (this.props.inline) {
      return (
        <div className="errorbox" role="alert">
          <p>
            <strong>Something went wrong in {this.props.label ?? 'this view'}</strong>
          </p>
          <p className="muted">{this.state.error.message || 'Unexpected rendering error.'}</p>
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" className="btn" onClick={this.reset}>
              Try again
            </button>
            <button type="button" className="btn" onClick={() => location.reload()}>
              Reload
            </button>
          </div>
        </div>
      );
    }
    return (
      <div className="blocking" role="alert">
        <h1>Something broke on this screen</h1>
        <p>The rest of your data is safe. Reload to start again, or go back to the landing page.</p>
        <p className="mono muted">{this.state.error.message}</p>
        <div style={{ display: 'flex', gap: 8 }}>
          <button type="button" className="btn primary" onClick={() => location.reload()}>
            Reload
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => {
              location.hash = '#/';
              this.reset();
            }}
          >
            Landing page
          </button>
        </div>
      </div>
    );
  }
}
