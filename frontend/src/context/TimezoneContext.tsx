import React, { createContext, useState, useEffect, useContext, ReactNode } from 'react';
import api from '../services/api';
import { GeneralSetting } from '../types';

const DEFAULT_TZ = 'America/Chicago';

interface TimezoneContextType {
  timezone: string;
  setTimezone: (tz: string) => void;
}

export const TimezoneContext = createContext<TimezoneContextType>({
  timezone: DEFAULT_TZ,
  setTimezone: () => {},
});

export function TimezoneProvider({ children }: { children: ReactNode }) {
  const [timezone, setTimezone] = useState(DEFAULT_TZ);

  useEffect(() => {
    api.get<GeneralSetting[]>('/admin/settings')
      .then(res => {
        const s = res.data.find(s => s.key === 'timezone');
        if (s?.value) setTimezone(s.value);
      })
      .catch(() => {});
  }, []);

  return (
    <TimezoneContext.Provider value={{ timezone, setTimezone }}>
      {children}
    </TimezoneContext.Provider>
  );
}

export function useTimezone() {
  return useContext(TimezoneContext);
}
