import axios from 'axios';
import { create } from 'zustand';

export type UserRole = 'ADMIN' | 'DEVELOPER' | 'TESTER' | 'VIEWER';

export interface User {
  id: string;
  email: string;
  full_name: string;
  role: UserRole;
  is_active: boolean;
  must_change_password?: boolean;
  created_at: string;
}

interface AuthState {
  user: User | null;
  token: string | null;
  isSessionExpired: boolean;
  isAuthInitializing: boolean;
  setAuth: (user: User, token: string) => void;
  updateUser: (updatedUser: Partial<User>) => void;
  logout: () => void;
  bootstrapSession: () => Promise<void>;
  setSessionExpired: (expired: boolean) => void;
  expireSessionOnce: () => void;
}

const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL !== undefined
    ? import.meta.env.VITE_API_BASE_URL
    : typeof window !== 'undefined' && window.location.protocol === 'https:'
      ? ''
      : 'http://localhost:8000';

let inflightRefreshPromise: Promise<{ access_token: string; user: User } | null> | null = null;

async function runWithNavigatorLock<T>(fn: () => Promise<T>): Promise<T> {
  const nav = typeof navigator !== 'undefined' ? navigator : undefined;
  const locks = nav && (nav as Navigator & { locks?: LockManager }).locks;
  if (locks && typeof locks.request === 'function') {
    return locks.request('astra-refresh', { mode: 'exclusive' }, fn);
  }
  return fn();
}

export async function refreshSessionSingleFlight(): Promise<{ access_token: string; user: User }> {
  if (!inflightRefreshPromise) {
    inflightRefreshPromise = runWithNavigatorLock(async () => {
      const res = await axios.post(
        `${API_BASE_URL}/api/v1/auth/refresh`,
        {},
        { withCredentials: true }
      );
      return res.data;
    }).finally(() => {
      inflightRefreshPromise = null;
    });
  }
  const data = await inflightRefreshPromise;
  if (!data || !data.access_token) {
    throw new Error('Refresh response missing access_token');
  }
  return data;
}

// Purge any legacy token keys from localStorage so access tokens exist in memory only.
try {
  localStorage.removeItem('astra_token');
  localStorage.removeItem('token');
} catch {
  // Ignore storage restrictions
}

const savedUserStr = (() => {
  try {
    return localStorage.getItem('astra_user');
  } catch {
    return null;
  }
})();
let savedUser: User | null = null;
if (savedUserStr) {
  try {
    savedUser = JSON.parse(savedUserStr);
  } catch {
    savedUser = null;
  }
}

export const useAuthStore = create<AuthState>((set, get) => ({
  user: savedUser,
  token: null,
  isSessionExpired: false,
  isAuthInitializing: true,
  setAuth: (user, token) => {
    try {
      localStorage.removeItem('astra_token');
      localStorage.removeItem('token');
      localStorage.setItem('astra_user', JSON.stringify(user));
    } catch {
      // Ignore storage errors
    }
    set({ user, token, isSessionExpired: false, isAuthInitializing: false });
  },
  updateUser: (updatedUser) => {
    const current = get().user;
    if (!current) return;
    const merged = { ...current, ...updatedUser };
    try {
      localStorage.setItem('astra_user', JSON.stringify(merged));
    } catch {
      // Ignore storage errors
    }
    set({ user: merged });
  },
  logout: () => {
    const currentToken = get().token;
    if (currentToken) {
      axios
        .post(
          `${API_BASE_URL}/api/v1/auth/logout`,
          {},
          {
            withCredentials: true,
            headers: { Authorization: `Bearer ${currentToken}` },
          }
        )
        .catch(() => {});
    }
    try {
      localStorage.removeItem('astra_token');
      localStorage.removeItem('token');
      localStorage.removeItem('astra_user');
    } catch {
      // Ignore storage errors
    }
    set({ user: null, token: null, isSessionExpired: false, isAuthInitializing: false });
  },
  bootstrapSession: async () => {
    const currentToken = get().token;
    if (currentToken) {
      set({ isAuthInitializing: false });
      return;
    }
    try {
      const { access_token, user } = await refreshSessionSingleFlight();
      if (access_token && user) {
        try {
          localStorage.setItem('astra_user', JSON.stringify(user));
        } catch {
          // Ignore storage errors
        }
        set({ user, token: access_token, isSessionExpired: false, isAuthInitializing: false });
        return;
      }
    } catch {
      try {
        localStorage.removeItem('astra_user');
      } catch {
        // Ignore storage errors
      }
    }
    set({ user: null, token: null, isAuthInitializing: false });
  },
  setSessionExpired: (expired: boolean) => {
    set({ isSessionExpired: expired });
  },
  expireSessionOnce: () => {
    if (get().isSessionExpired && get().token === null) {
      return;
    }
    try {
      localStorage.removeItem('astra_token');
      localStorage.removeItem('token');
      localStorage.removeItem('astra_user');
    } catch {
      // Ignore storage errors
    }
    set({ user: null, token: null, isSessionExpired: true, isAuthInitializing: false });
  },
}));
