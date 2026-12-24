/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { createContext, useContext, useState } from 'react';

type Settings = {
  wssEndpoint: string,
  clientId: string,
  cognitoDomain: string,
  cloudfrontEndpoint: string,
  // For "Continue an existing meeting…" (reopenMeeting): LMA's REST API base
  // URL, and the AppSync endpoint that stacks predating it bake in instead.
  apiEndpoint?: string,
  graphqlEndpoint?: string,
  recordingDisclaimer: string,
  recordingMessage: string,
  stopRecordingMessage: string
}

const initialSettings = {} as Settings;
const SettingsContext = createContext(initialSettings);

function SettingsProvider({ children }: any) {
  let settingsJson = {} ;
  const xhr = new XMLHttpRequest();
  xhr.open('GET', 'lma_config.json', false);
  xhr.send();

  if (xhr.status === 200) {
    // Success!
    settingsJson = JSON.parse(xhr.responseText);
  }

  const [settings, setSettings] = useState(settingsJson as Settings);
  
  // Load settings from a file
  /*useEffect(() => {
    const loadSettings = async () => {
      const response = await fetch('lma_config.json');
      const data = await response.json();
      setSettings(data);
    };

    loadSettings();
  }, []);*/

  return (
    <SettingsContext.Provider value={ settings }>
      {children}
    </SettingsContext.Provider>
  );
}
export function useSettings() { 
  return useContext(SettingsContext);
}
export default SettingsProvider;