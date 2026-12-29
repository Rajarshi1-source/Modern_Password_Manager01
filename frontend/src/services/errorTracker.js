/**
 * Error Tracking Service
 * ======================
 * 
 * Centralized error tracking, logging, and reporting for the frontend.
 * 
 * Features:
 * - Error capturing and logging
 * - Error grouping and deduplication
 * - Stack trace analysis
 * - User context tracking
 * - Error reporting to backend
 * - Error rate monitoring
 * 
 * Usage:
 *   import { errorTracker } from './services/errorTracker';
 *   
 *   // Track error
 *   errorTracker.captureError(error, 'ComponentName', { user: 'john' });
 *   
 *   // Track with severity
 *   errorTracker.captureError(error, 'API', { endpoint: '/api/data' }, 'critical');
 *   
 *   // Get error statistics
 *   const stats = errorTracker.getStatistics();
 */

import axios from 'axios';

/**
 * The code locations of a stack trace. The text above them is dropped because it
 * repeats the error message, and so are the query and fragment of each URL.
 */
export function stackFrames(error) {
  const stack = String(error?.stack || '');
  const message = String(error?.message || '');
  // Only a message that spans lines, or is the whole first line, can look like a
  // frame. Any other match may be inside a real one: Firefox stacks have no header.
  const strip = message.includes('\n') || stack.startsWith(`${message}\n`);
  // Safari's own names are the only ones with a space: any other could be a message.
  return (strip ? stack.replace(message, '') : stack).split('\n')
    .filter((line) => /^\s*at \S.*:\d+:\d+\)?$/.test(line) || /^(?:[^\s@]*|(?:global|module|eval) code)@\S+:\d+:\d+$/.test(line))
    .slice(0, 30)
    // The first group keeps a Firefox function name, which can be private: `#f@https://...`.
    .map((line) => line.replace(/(^[^\s@]*@)|[?#]\S*(?=:\d+:\d+(?:\)|$))/g, '$1'));
}

class ErrorTracker {
  constructor() {
    this.errors = [];
    this.errorGroups = new Map();
    this.maxErrors = 100; // Keep last 100 errors
    this.reportingEnabled = true;
    this.reportingEndpoint = '/api/performance/frontend/';
    this.userContext = {};
    this.sessionId = this.generateSessionId();
    
    // Error rate tracking
    this.errorCounts = {
      total: 0,
      // Prototype-less maps: the keys (error type/severity/context) can come
      // from caller-supplied data, so '__proto__' must stay an ordinary key.
      byType: Object.create(null),
      bySeverity: Object.create(null),
      byContext: Object.create(null)
    };
    
    // Initialize global error handlers
    this.initializeGlobalHandlers();
  }

  /**
   * Generate unique session ID
   */
  generateSessionId() {
    // Use crypto.getRandomValues so the session id is unpredictable.
    // Math.random() is not cryptographically secure and should never be
    // used for any value that gates security decisions.
    const bytes = new Uint8Array(16);
    (globalThis.crypto || crypto).getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  /**
   * Initialize global error handlers
   */
  initializeGlobalHandlers() {
    // Unhandled promise rejections
    window.addEventListener('unhandledrejection', (event) => {
      this.captureError(
        event.reason instanceof Error ? event.reason : new Error(event.reason),
        'UnhandledPromiseRejection',
        { promise: true },
        'error'
      );
    });

    // Global errors
    window.addEventListener('error', (event) => {
      this.captureError(
        event.error || new Error(event.message),
        'GlobalError',
        {
          filename: event.filename,
          lineno: event.lineno,
          colno: event.colno
        },
        'error'
      );
    });

    // Console error override (optional - for capturing console.error calls)
    this.originalConsoleError = console.error;
    console.error = (...args) => {
      // Prevent infinite loop: don't capture errors from errorTracker itself
      const errorString = args.join(' ');
      if (!errorString.includes('[ErrorTracker]')) {
        // The arguments themselves are not kept: an Axios error holds the
        // request it failed on, which can include a password.
        this.captureError(
          args.find((arg) => arg instanceof Error) || new Error(errorString),
          'ConsoleError',
          {},
          'warning'
        );
      }
      this.originalConsoleError.apply(console, args);
    };
  }

  /**
   * Set user context for error tracking
   */
  setUserContext(context) {
    this.userContext = {
      ...this.userContext,
      ...context,
      timestamp: new Date().toISOString()
    };
  }

  /**
   * Clear user context (e.g., on logout)
   */
  clearUserContext() {
    this.userContext = {};
  }

  /**
   * Capture and track an error
   */
  captureError(error, context = 'Unknown', metadata = {}, severity = 'error') {
    // Create error entry
    const errorEntry = {
      id: this.generateErrorId(),
      timestamp: new Date().toISOString(),
      sessionId: this.sessionId,
      
      // Error details
      type: error.name || 'Error',
      message: error.message || String(error),
      stack: error.stack || new Error().stack,
      frames: stackFrames(error),
      status: error.response?.status,
      
      // Context
      context: context,
      severity: severity,
      
      // Metadata
      metadata: {
        ...metadata,
        url: window.location.href,
        userAgent: navigator.userAgent,
        viewport: {
          width: window.innerWidth,
          height: window.innerHeight
        }
      },
      
      // User context
      user: { ...this.userContext }
    };

    // Add to errors array
    this.errors.push(errorEntry);

    // Maintain max errors limit
    if (this.errors.length > this.maxErrors) {
      this.errors.shift();
    }

    // Group similar errors
    this.groupError(errorEntry);

    // Update statistics
    this.updateStatistics(errorEntry);

    // Log to console in development (use original to avoid infinite loop)
    if (process.env.NODE_ENV === 'development' && this.originalConsoleError) {
      this.originalConsoleError(`[ErrorTracker] ${severity.toUpperCase()}:`, {
        context,
        message: errorEntry.message,
        metadata,
        error
      });
    }

    // Report to backend if enabled
    if (this.reportingEnabled) {
      this.reportError(errorEntry);
    }

    return errorEntry.id;
  }

  /**
   * Generate unique error ID
   */
  generateErrorId() {
    const bytes = new Uint8Array(8);
    (globalThis.crypto || crypto).getRandomValues(bytes);
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    return `err_${Date.now()}_${hex}`;
  }

  /**
   * Group similar errors together
   */
  groupError(errorEntry) {
    // Create fingerprint for grouping
    const fingerprint = this.createErrorFingerprint(errorEntry);

    if (this.errorGroups.has(fingerprint)) {
      // Increment count for existing group
      const group = this.errorGroups.get(fingerprint);
      group.count++;
      group.lastSeen = errorEntry.timestamp;
      group.instances.push(errorEntry.id);
    } else {
      // Create new group
      this.errorGroups.set(fingerprint, {
        fingerprint,
        type: errorEntry.type,
        message: errorEntry.message,
        context: errorEntry.context,
        count: 1,
        firstSeen: errorEntry.timestamp,
        lastSeen: errorEntry.timestamp,
        instances: [errorEntry.id]
      });
    }
  }

  /**
   * Create fingerprint for error grouping
   */
  createErrorFingerprint(errorEntry) {
    // Use type, message, and first line of stack for fingerprint
    const stackLine = errorEntry.stack ? errorEntry.stack.split('\n')[1] : '';
    return `${errorEntry.type}:${errorEntry.message}:${stackLine}`.replace(/\s+/g, '');
  }

  /**
   * Update error statistics
   */
  updateStatistics(errorEntry) {
    // Total count
    this.errorCounts.total++;

    // By type
    this.errorCounts.byType[errorEntry.type] = (this.errorCounts.byType[errorEntry.type] || 0) + 1;

    // By severity
    this.errorCounts.bySeverity[errorEntry.severity] = (this.errorCounts.bySeverity[errorEntry.severity] || 0) + 1;

    // By context
    this.errorCounts.byContext[errorEntry.context] = (this.errorCounts.byContext[errorEntry.context] || 0) + 1;
  }

  /**
   * Report error to backend. Only the fields named here are sent. Messages,
   * metadata, user context and page URLs can hold passwords, decrypted data or
   * link tokens (Chrome's JSON.parse errors quote the text), so they stay here.
   */
  async reportError(errorEntry) {
    try {
      await axios.post(this.reportingEndpoint, {
        type: 'error',
        error: {
          id: errorEntry.id,
          type: errorEntry.type,
          frames: errorEntry.frames,
          status: errorEntry.status,
          context: errorEntry.context,
          severity: errorEntry.severity,
          timestamp: errorEntry.timestamp
        },
        session: this.sessionId
      });
    } catch (error) {
      // Don't let error reporting break the application
      console.warn('Failed to report error to backend:', error);
    }
  }

  /**
   * Get all errors
   */
  getErrors(filters = {}) {
    let filteredErrors = [...this.errors];

    // Filter by severity
    if (filters.severity) {
      filteredErrors = filteredErrors.filter(e => e.severity === filters.severity);
    }

    // Filter by context
    if (filters.context) {
      filteredErrors = filteredErrors.filter(e => e.context === filters.context);
    }

    // Filter by type
    if (filters.type) {
      filteredErrors = filteredErrors.filter(e => e.type === filters.type);
    }

    // Filter by time range
    if (filters.since) {
      const since = new Date(filters.since);
      filteredErrors = filteredErrors.filter(e => new Date(e.timestamp) >= since);
    }

    return filteredErrors;
  }

  /**
   * Get error groups
   */
  getErrorGroups() {
    return Array.from(this.errorGroups.values());
  }

  /**
   * Get error statistics
   */
  getStatistics() {
    const errorRate = this.calculateErrorRate();

    return {
      total: this.errorCounts.total,
      byType: { ...this.errorCounts.byType },
      bySeverity: { ...this.errorCounts.bySeverity },
      byContext: { ...this.errorCounts.byContext },
      errorRate: errorRate,
      totalGroups: this.errorGroups.size,
      sessionId: this.sessionId
    };
  }

  /**
   * Calculate error rate (errors per minute)
   */
  calculateErrorRate() {
    if (this.errors.length === 0) return 0;

    const now = new Date();
    const oneMinuteAgo = new Date(now - 60000);

    const recentErrors = this.errors.filter(e => 
      new Date(e.timestamp) >= oneMinuteAgo
    );

    return recentErrors.length;
  }

  /**
   * Get error by ID
   */
  getErrorById(id) {
    return this.errors.find(e => e.id === id);
  }

  /**
   * Clear all errors
   */
  clearErrors() {
    this.errors = [];
    this.errorGroups.clear();
    this.errorCounts = {
      total: 0,
      // Prototype-less maps: the keys (error type/severity/context) can come
      // from caller-supplied data, so '__proto__' must stay an ordinary key.
      byType: Object.create(null),
      bySeverity: Object.create(null),
      byContext: Object.create(null)
    };
  }

  /**
   * Enable error reporting
   */
  enableReporting() {
    this.reportingEnabled = true;
  }

  /**
   * Disable error reporting
   */
  disableReporting() {
    this.reportingEnabled = false;
  }

  /**
   * Set reporting endpoint
   */
  setReportingEndpoint(endpoint) {
    this.reportingEndpoint = endpoint;
  }

  /**
   * Export errors as JSON
   */
  exportErrors() {
    return {
      sessionId: this.sessionId,
      errors: this.errors,
      groups: this.getErrorGroups(),
      statistics: this.getStatistics(),
      exportedAt: new Date().toISOString()
    };
  }

  /**
   * Capture API error
   */
  captureAPIError(error, endpoint) {
    const metadata = {
      endpoint,
      statusCode: error.response?.status
    };

    const severity = error.response?.status >= 500 ? 'critical' : 'error';

    return this.captureError(error, 'APIError', metadata, severity);
  }

  /**
   * Capture component error
   */
  captureComponentError(error, componentName) {
    return this.captureError(error, `Component:${componentName}`, {}, 'error');
  }

  /**
   * Capture validation error
   */
  captureValidationError(message, field) {
    return this.captureError(
      new Error(message),
      'ValidationError',
      { field },
      'warning'
    );
  }

  /**
   * Capture network error
   */
  captureNetworkError(error, url) {
    return this.captureError(
      error,
      'NetworkError',
      { url, online: navigator.onLine },
      'error'
    );
  }
}

// Create singleton instance
export const errorTracker = new ErrorTracker();

// Export class for testing
export { ErrorTracker };

// Export helper functions
export const captureError = (error, context, metadata, severity) => 
  errorTracker.captureError(error, context, metadata, severity);

export const captureAPIError = (error, endpoint) => 
  errorTracker.captureAPIError(error, endpoint);

export const captureComponentError = (error, componentName) => 
  errorTracker.captureComponentError(error, componentName);

export const setUserContext = (context) => 
  errorTracker.setUserContext(context);

export const clearUserContext = () => 
  errorTracker.clearUserContext();

export default errorTracker;

