import ReconnectingWebSocket from 'reconnecting-websocket';
import { type WebsocketClient, type WebsocketConnection } from '..';

class WebsocketConnectionWeb implements WebsocketConnection {
  constructor(path: string) {
    this.rws = new ReconnectingWebSocket(path, [], {
      WebSocket,
      minReconnectionDelay: 15000,
      connectionTimeout: 15000,
      reconnectionDelayGrowFactor: 2,
      maxRetries: Infinity,
      maxReconnectionDelay: 300000,
    });
  }

  public rws: ReconnectingWebSocket;

  public send: (message: string) => void = (message: string) => {
    this.rws.send(message);
  };

  public close: () => void = () => {
    this.rws.close();
  };

  public onOpen: (event: () => void) => void = (event) => {
    this.rws.addEventListener('open', event);
  };

  public onMessage: (event: (message: object) => void) => void = (event) => {
    this.rws.addEventListener('message', event);
  };

  public onClose: (event: () => void) => void = (event) => {
    this.rws.addEventListener('close', event);
  };

  public onError: (event: (error: object) => void) => void = (event) => {
    this.rws.addEventListener('error', event);
  };

  public getReadyState: () => number = () => this.rws.readyState;
}

class WebsocketWebClient implements WebsocketClient {
  public open: (path: string, signal?: AbortSignal) => Promise<WebsocketConnection> = async (
    path,
    signal,
  ) => {
    return await new Promise<WebsocketConnection>((resolve, reject) => {
      if (signal?.aborted) {
        reject(new Error('Websocket connection aborted.'));
        return;
      }
      try {
        const connection = new WebsocketConnectionWeb(path);
        const abort = (): void => {
          connection.close();
          reject(new Error('Websocket connection aborted.'));
        };
        signal?.addEventListener('abort', abort);
        connection.rws.addEventListener('open', () => {
          signal?.removeEventListener('abort', abort);
          resolve(connection);
        });
      } catch {
        reject(new Error('Failed to establish a websocket connection.'));
      }
    });
  };
}

export default WebsocketWebClient;
