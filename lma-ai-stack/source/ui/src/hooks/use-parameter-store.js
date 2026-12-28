/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useState, useEffect } from 'react';

import { SSMClient, GetParameterCommand } from '@aws-sdk/client-ssm';
// import { useState, useEffect } from 'react';
import awsExports from '../aws-exports';
import runtimeEnv from '../runtime-env';
import { isLocalMode, localSettings } from '../auth/local-mode';

const LCA_PARAMETER_NAME = runtimeEnv.VITE_SETTINGS_PARAMETER;

const useParameterStore = (creds) => {
  const [settings, setSettings] = useState({});

  const refreshSettings = async (credentials) => {
    let lcaSettings = {};

    // A local deployment's settings come with its runtime-config.json.
    if (isLocalMode()) {
      setSettings(localSettings());
      return;
    }

    if (credentials) {
      const ssmClient = new SSMClient({ credentials, region: awsExports.aws_project_region });
      const getParameterCmd = new GetParameterCommand({ Name: LCA_PARAMETER_NAME });
      const response = await ssmClient.send(getParameterCmd);
      if (response.Parameter?.Value) {
        lcaSettings = JSON.parse(response.Parameter.Value);
        console.log(response.Parameter.Value);
      }
    }
    setSettings(lcaSettings);
  };

  useEffect(() => {
    refreshSettings(creds);
  }, []);

  return settings;
};

export default useParameterStore;
