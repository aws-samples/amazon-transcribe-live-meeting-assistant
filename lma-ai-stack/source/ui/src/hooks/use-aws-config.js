/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useState, useEffect } from 'react';
import { Amplify } from 'aws-amplify';
import awsExports from '../aws-exports';
import { isLocalMode } from '../auth/local-mode';

const useAwsConfig = () => {
  const [awsConfig, setAwsConfig] = useState();
  useEffect(() => {
    // A local deployment has no user pool or identity pool to configure.
    if (!isLocalMode()) Amplify.configure(awsExports);
    setAwsConfig(awsExports);
  }, []);
  return awsConfig;
};

export default useAwsConfig;
