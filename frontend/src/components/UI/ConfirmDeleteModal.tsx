import React from 'react';
import { AlertTriangle } from 'lucide-react';

interface Props {
  title: string;
  message: string;
  onConfirm: () => void;
  onCancel: () => void;
  loading?: boolean;
  confirmLabel?: string;
  loadingLabel?: string;
  danger?: boolean;
}

export default function ConfirmDeleteModal({ title, message, onConfirm, onCancel, loading, confirmLabel = 'Delete', loadingLabel = 'Deleting...', danger = true }: Props) {
  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-sm shadow-2xl">
        <div className="p-6">
          <div className="flex items-center gap-3 mb-4">
            {danger && (
              <div className="w-10 h-10 rounded-full bg-red-900/30 flex items-center justify-center shrink-0">
                <AlertTriangle className="w-5 h-5 text-red-400" />
              </div>
            )}
            <h2 className="text-base font-semibold text-white">{title}</h2>
          </div>
          <p className="text-sm text-gray-400 mb-6">{message}</p>
          <div className="flex gap-3">
            <button onClick={onCancel} disabled={loading} className="btn-secondary flex-1">
              Cancel
            </button>
            <button
              onClick={onConfirm}
              disabled={loading}
              className={danger
                ? 'flex-1 px-4 py-2 bg-red-600 hover:bg-red-500 text-white text-sm font-medium rounded-lg transition-colors disabled:opacity-50'
                : 'btn-primary flex-1'}
            >
              {loading ? loadingLabel : confirmLabel}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
