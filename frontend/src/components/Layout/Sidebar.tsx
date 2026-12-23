import React from 'react';
import { useAuth } from '../../hooks/useAuth';
import { NavLink } from 'react-router-dom';
import {
  LayoutDashboard,
  Archive,
  Settings,
  Database,
  ScrollText,
} from 'lucide-react';

const navItems = [
  { label: 'Dashboard', to: '/',         icon: LayoutDashboard, end: true },
  { label: 'Backups',   to: '/backups',  icon: Archive,         end: false },
  { label: 'Job Log',   to: '/job-log',  icon: ScrollText,      end: false },
  { label: 'Settings',  to: '/settings', icon: Settings,        end: false, adminOnly: true },
];

export default function Sidebar() {
  const { user } = useAuth();
  return (
    <aside className="w-64 bg-gray-900 border-r border-gray-800 flex flex-col min-h-screen">
      {/* Logo */}
      <div className="flex items-center gap-3 px-6 py-5 border-b border-gray-800">
        <Database className="w-7 h-7 text-primary-400" />
        <div>
          <div className="text-sm font-bold text-white leading-tight">vCenter Backup</div>
          <div className="text-xs text-gray-500">Manager</div>
        </div>
      </div>

      {/* Nav */}
      <nav className="flex-1 px-3 py-4 space-y-1">
        {navItems.filter((item) => !item.adminOnly || user?.is_admin).map((item) => (
          <NavLink
            key={item.label}
            to={item.to}
            end={item.end ?? false}
            className={({ isActive }) =>
              `flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-colors ${
                isActive
                  ? 'bg-primary-600 text-white'
                  : 'text-gray-400 hover:text-gray-100 hover:bg-gray-800'
              }`
            }
          >
            <item.icon className="w-5 h-5" />
            {item.label}
          </NavLink>
        ))}
      </nav>

      {/* Footer */}
      <div className="px-4 py-3 border-t border-gray-800 text-xs text-gray-600">
        v1.0.0
      </div>
    </aside>
  );
}
