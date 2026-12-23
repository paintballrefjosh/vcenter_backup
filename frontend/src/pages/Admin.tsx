import React from 'react';
import { Routes, Route, NavLink, Navigate } from 'react-router-dom';
import GeneralSettings from '../components/Admin/GeneralSettings';
import BackupTargets from '../components/Admin/BackupTargets';
import VCenterSources from '../components/Admin/VCenterSources';
import AlertsConfig from '../components/Admin/AlertsConfig';
import UsersTab from '../pages/Users';
import { Sliders, HardDrive, Server, Bell, Users } from 'lucide-react';

const tabs = [
  { label: 'General',        to: '/settings/general', icon: Sliders },
  { label: 'Backup Targets', to: '/settings/targets',  icon: HardDrive },
  { label: 'vCenter Sources',to: '/settings/vcenter',  icon: Server },
  { label: 'Alerts',         to: '/settings/alerts',   icon: Bell },
  { label: 'Users',          to: '/settings/users',    icon: Users },
];

export default function Admin() {
  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-bold text-white">Settings</h1>
        <p className="text-gray-500 text-sm">Manage system configuration and users</p>
      </div>

      {/* Tab Navigation */}
      <div className="flex gap-1 border-b border-gray-800 overflow-x-auto">
        {tabs.map((tab) => (
          <NavLink
            key={tab.label}
            to={tab.to}
            className={({ isActive }) =>
              `flex items-center gap-2 px-4 py-2.5 text-sm font-medium border-b-2 transition-colors -mb-px whitespace-nowrap ${
                isActive
                  ? 'border-primary-500 text-primary-400'
                  : 'border-transparent text-gray-400 hover:text-gray-200'
              }`
            }
          >
            <tab.icon className="w-4 h-4" />
            {tab.label}
          </NavLink>
        ))}
      </div>

      <Routes>
        <Route index element={<Navigate to="general" replace />} />
        <Route path="general" element={<GeneralSettings />} />
        <Route path="targets" element={<BackupTargets />} />
        <Route path="vcenter" element={<VCenterSources />} />
        <Route path="alerts" element={<AlertsConfig />} />
        <Route path="users" element={<UsersTab />} />
      </Routes>
    </div>
  );
}
