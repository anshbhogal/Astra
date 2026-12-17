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
}

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000';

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
      const res = await axios.post(
        `${API_BASE_URL}/api/v1/auth/refresh`,
        {},
        { withCredentials: true }
      );
      const { access_token, user } = res.data || {};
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
}));
