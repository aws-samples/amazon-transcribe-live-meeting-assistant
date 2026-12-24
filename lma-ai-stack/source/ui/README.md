# How to run LMA UI Locally:

1. To get the LMA UI to run locally, you will need to configure a `.env` file in the `/lma-ai-stack/source/ui/` folder. The contents of the `.env` file must contain the environment variables listed below along with their values. 

The values may be found in the Outputs of the nested AISTACK stack under `LocalUITestingEnv`.
Example contents of `.env` file:

```
VITE_USER_POOL_ID=us-west-2_XXXXXXXXX
VITE_USER_POOL_CLIENT_ID=XXXXXXXXXXXXXXXXXXXXXXXXXX
VITE_IDENTITY_POOL_ID=us-west-2:XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX
VITE_AWS_REGION=us-west-2
VITE_AWS_URL_SUFFIX=amazonaws.com
VITE_SETTINGS_PARAMETER=CFN-LMASettingsParameter-XXXXXXXXXXXX
VITE_CLOUDFRONT_DOMAIN=https://dXXXXXXXXXXXXX.cloudfront.net/
VITE_LMA_API_URL=https://XXXXXXXXXX.execute-api.us-west-2.amazonaws.com/prod
VITE_LMA_REALTIME_URL=wss://XXXXXXXXXX.execute-api.us-west-2.amazonaws.com/live
VITE_LMA_REALTIME_MODE=websocket
```

The output also lists the MCP server values (`VITE_ENABLE_MCP_SERVER`,
`VITE_MCP_SERVER_*`), `VITE_ALLOWED_EMBED_ORIGINS` and `VITE_OAUTH_CALLBACK_URL`;
copy the whole output.


2. Make sure you have NodeJS 16+ installed.
3. Run `npm install` to install dependencies
4. Run `npm run start` to start the local development mode.
5. Open [http://localhost:3000](http://localhost:3000) to view it in the browser.


Default React App Readme Below:

-------------------------------------------

# Getting Started with Create React App

This project was bootstrapped with [Create React App](https://github.com/facebook/create-react-app).

## Available Scripts

In the project directory, you can run:

### `npm start`

Runs the app in the development mode.\
Open [http://localhost:3000](http://localhost:3000) to view it in the browser.

The page will reload if you make edits.\
You will also see any lint errors in the console.

### `npm test`

Launches the test runner in the interactive watch mode.\
See the section about [running tests](https://facebook.github.io/create-react-app/docs/running-tests) for more information.

### `npm run build`

Builds the app for production to the `build` folder.\
It correctly bundles React in production mode and optimizes the build for the best performance.

The build is minified and the filenames include the hashes.\
Your app is ready to be deployed!

See the section about [deployment](https://facebook.github.io/create-react-app/docs/deployment) for more information.

### `npm run eject`

**Note: this is a one-way operation. Once you `eject`, you can’t go back!**

If you aren’t satisfied with the build tool and configuration choices, you can `eject` at any time. This command will remove the single build dependency from your project.

Instead, it will copy all the configuration files and the transitive dependencies (webpack, Babel, ESLint, etc) right into your project so you have full control over them. All of the commands except `eject` will still work, but they will point to the copied scripts so you can tweak them. At this point you’re on your own.

You don’t have to ever use `eject`. The curated feature set is suitable for small and middle deployments, and you shouldn’t feel obligated to use this feature. However we understand that this tool wouldn’t be useful if you couldn’t customize it when you are ready for it.

## Learn More

You can learn more in the [Create React App documentation](https://facebook.github.io/create-react-app/docs/getting-started).

To learn React, check out the [React documentation](https://reactjs.org/).

### Code Splitting

This section has moved here: [https://facebook.github.io/create-react-app/docs/code-splitting](https://facebook.github.io/create-react-app/docs/code-splitting)

### Analyzing the Bundle Size

This section has moved here: [https://facebook.github.io/create-react-app/docs/analyzing-the-bundle-size](https://facebook.github.io/create-react-app/docs/analyzing-the-bundle-size)

### Making a Progressive Web App

This section has moved here: [https://facebook.github.io/create-react-app/docs/making-a-progressive-web-app](https://facebook.github.io/create-react-app/docs/making-a-progressive-web-app)

### Advanced Configuration

This section has moved here: [https://facebook.github.io/create-react-app/docs/advanced-configuration](https://facebook.github.io/create-react-app/docs/advanced-configuration)

### Deployment

This section has moved here: [https://facebook.github.io/create-react-app/docs/deployment](https://facebook.github.io/create-react-app/docs/deployment)

### `npm run build` fails to minify

This section has moved here: [https://facebook.github.io/create-react-app/docs/troubleshooting#npm-run-build-fails-to-minify](https://facebook.github.io/create-react-app/docs/troubleshooting#npm-run-build-fails-to-minify)
