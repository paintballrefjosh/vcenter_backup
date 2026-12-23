import React, { useState } from 'react';
import { Bell, LogOut, User, ChevronDown } from 'lucide-react';
import { useAuth } from '../../hooks/useAuth';

export default function Header() {
  const { user, logout } = useAuth();
  const [menuOpen, setMenuOpen] = useState(false);

  return (
    <header className="h-16 bg-gray-900 border-b border-gray-800 flex items-center justify-between px-6">
      <div className="text-sm text-gray-400">
        vCenter Backup Manager
      </div>

      <div className="flex items-center gap-4">
        {/* Notifications bell */}
        <button className="relative p-2 text-gray-400 hover:text-gray-100 rounded-lg hover:bg-gray-800 transition-colors">
          <Bell className="w-5 h-5" />
          <span className="absolute top-1 right-1 w-2 h-2 bg-red-500 rounded-full" />
        </button>

        {/* User menu */}
        <div className="relative">
          <button
            onClick={() => setMenuOpen(!menuOpen)}
            className="flex items-center gap-2 px-3 py-2 rounded-lg hover:bg-gray-800 transition-colors text-sm"
          >
            <div className="w-7 h-7 rounded-full bg-primary-600 flex items-center justify-center text-white font-medium text-xs">
              {user?.username?.[0]?.toUpperCase() ?? 'U'}
            </div>
            <span className="text-gray-300">{user?.username}</span>
            <ChevronDown className="w-4 h-4 text-gray-500" />
          </button>

          {menuOpen && (
            <div className="absolute right-0 mt-2 w-48 bg-gray-800 border border-gray-700 rounded-xl shadow-xl z-50">
              <div className="px-4 py-3 border-b border-gray-700">
                <div className="text-sm font-medium text-white">{user?.username}</div>
                <div className="text-xs text-gray-400">{user?.email ?? 'No email'}</div>
                {user?.is_admin && (
                  <span className="inline-block mt-1 text-xs bg-primary-900 text-primary-300 px-2 py-0.5 rounded-full">
                    Admin
                  </span>
                )}
              </div>
              <button
                onClick={() => { setMenuOpen(false); logout(); }}
                className="w-full flex items-center gap-2 px-4 py-3 text-sm text-gray-300 hover:text-white hover:bg-gray-700 rounded-b-xl transition-colors"
              >
                <LogOut className="w-4 h-4" />
                Sign out
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
