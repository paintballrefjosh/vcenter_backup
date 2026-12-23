import React, { createContext, useState, useEffect, useContext, ReactNode } from 'react';
import api from '../services/api';
import { useAuth } from '../hooks/useAuth';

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

  const { isAuthenticated } = useAuth();

  useEffect(() => {
    if (!isAuthenticated) return;
    api.get<{ timezone: string | null }>('/dashboard/timezone')
      .then(res => { if (res.data.timezone) setTimezone(res.data.timezone); })
      .catch(() => {});
  }, [isAuthenticated]);

  return (
    <TimezoneContext.Provider value={{ timezone, setTimezone }}>
      {children}
    </TimezoneContext.Provider>
  );
}

export function useTimezone() {
  return useContext(TimezoneContext);
}
