import type { ApiError } from "./api/client";

export interface ErrorNoticeProps {
  error: ApiError;
  heading?: string;
  headingLevel?: 1 | 2;
  onRetry?: () => void;
  /** Offer Retry whatever the error says, for screens where retrying is the only way on. */
  alwaysRetry?: boolean;
}

/**
 * The one way this application shows an API failure.
 *
 * It renders the server's own message and, on a smaller line, its code: the two parts
 * an operator can act on. `details` is deliberately never shown, because it is a JSON
 * document and the packet forbids raw JSON, stack traces or the CSRF token on screen.
 * Retry appears only when repeating the request could plausibly end differently, which
 * is the server's `retryable` flag, or when there was no answer at all (status 0).
 */
export function ErrorNotice({
  error,
  heading,
  headingLevel = 2,
  onRetry,
  alwaysRetry = false,
}: ErrorNoticeProps) {
  const Heading = headingLevel === 1 ? "h1" : "h2";
  const showRetry = (alwaysRetry || error.retryable || error.status === 0) && onRetry !== undefined;
  return (
    <div className="error-notice" role="alert">
      {heading ? <Heading className="error-notice__heading">{heading}</Heading> : null}
      <p className="error-notice__message">{error.message}</p>
      <p className="error-notice__code">
        <code>{error.code}</code>
      </p>
      {showRetry ? (
        <button type="button" className="button" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}
