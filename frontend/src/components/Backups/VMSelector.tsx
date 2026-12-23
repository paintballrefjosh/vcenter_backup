import React, { useState, useMemo } from 'react';
import { VMInfo, VCenterServer } from '../../types';
import { Search, Monitor, CheckSquare, Square } from 'lucide-react';

interface Props {
  vms: VMInfo[];
  vcenterServers: VCenterServer[];
  selectedVMs: string[];
  onSelectionChange: (vmIds: string[]) => void;
}

export default function VMSelector({ vms, vcenterServers, selectedVMs, onSelectionChange }: Props) {
  const [search, setSearch] = useState('');
  const [filterVCenter, setFilterVCenter] = useState('all');

  const filtered = useMemo(() => {
    return vms.filter((vm) => {
      const matchSearch = vm.name.toLowerCase().includes(search.toLowerCase());
      const matchVCenter = filterVCenter === 'all' || String(vm.vcenter_id) === filterVCenter;
      return matchSearch && matchVCenter;
    });
  }, [vms, search, filterVCenter]);

  const toggleVM = (vmId: string) => {
    if (selectedVMs.includes(vmId)) {
      onSelectionChange(selectedVMs.filter((id) => id !== vmId));
    } else {
      onSelectionChange([...selectedVMs, vmId]);
    }
  };

  const toggleAll = () => {
    if (filtered.every((vm) => selectedVMs.includes(vm.vm_id))) {
      onSelectionChange(selectedVMs.filter((id) => !filtered.map((v) => v.vm_id).includes(id)));
    } else {
      const newIds = filtered.map((v) => v.vm_id).filter((id) => !selectedVMs.includes(id));
      onSelectionChange([...selectedVMs, ...newIds]);
    }
  };

  const allFilteredSelected = filtered.length > 0 && filtered.every((vm) => selectedVMs.includes(vm.vm_id));

  return (
    <div className="card h-full flex flex-col">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-base font-semibold text-white">Virtual Machines</h3>
        <span className="text-xs text-gray-500">{selectedVMs.length} selected</span>
      </div>

      <div className="flex gap-2 mb-3">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500" />
          <input
            type="text"
            placeholder="Search VMs..."
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="input pl-9 text-sm"
          />
        </div>
        <select
          value={filterVCenter}
          onChange={(e) => setFilterVCenter(e.target.value)}
          className="input text-sm w-36"
        >
          <option value="all">All vCenters</option>
          {vcenterServers.map((vc) => (
            <option key={vc.id} value={String(vc.id)}>{vc.name}</option>
          ))}
        </select>
      </div>

      <div className="flex items-center gap-2 mb-2 px-1">
        <button onClick={toggleAll} className="text-gray-400 hover:text-white">
          {allFilteredSelected ? (
            <CheckSquare className="w-4 h-4 text-primary-400" />
          ) : (
            <Square className="w-4 h-4" />
          )}
        </button>
        <span className="text-xs text-gray-500">Select all visible</span>
      </div>

      <div className="flex-1 overflow-y-auto space-y-1">
        {filtered.map((vm) => {
          const isSelected = selectedVMs.includes(vm.vm_id);
          return (
            <label
              key={vm.vm_id}
              className={`flex items-center gap-3 p-2.5 rounded-lg cursor-pointer transition-colors ${
                isSelected ? 'bg-primary-900/30 border border-primary-700/50' : 'hover:bg-gray-800 border border-transparent'
              }`}
            >
              <input
                type="checkbox"
                checked={isSelected}
                onChange={() => toggleVM(vm.vm_id)}
                className="hidden"
              />
              {isSelected ? (
                <CheckSquare className="w-4 h-4 text-primary-400 shrink-0" />
              ) : (
                <Square className="w-4 h-4 text-gray-500 shrink-0" />
              )}
              <Monitor className={`w-4 h-4 shrink-0 ${vm.power_state === 'poweredOn' ? 'text-green-400' : 'text-gray-500'}`} />
              <div className="flex-1 min-w-0">
                <div className="text-sm font-medium text-gray-200 truncate">{vm.name}</div>
                <div className="text-xs text-gray-500">{vm.vcenter_name} · {vm.cpu_count}vCPU · {(vm.memory_mb / 1024).toFixed(0)}GB</div>
              </div>
              <span className={`text-xs px-1.5 py-0.5 rounded shrink-0 ${
                vm.power_state === 'poweredOn' ? 'bg-green-900/50 text-green-400' : 'bg-gray-800 text-gray-500'
              }`}>
                {vm.power_state === 'poweredOn' ? 'On' : 'Off'}
              </span>
            </label>
          );
        })}
        {filtered.length === 0 && (
          <p className="text-gray-500 text-sm text-center py-8">No VMs found.</p>
        )}
      </div>
    </div>
  );
}
