Imports System.IO
Imports System.Threading

Namespace Services

    ''' <summary>
    ''' Fetches a client update from the café server while nobody uses this PC and hands it
    ''' to the watchdog service (PnxSystem/ClientUpdater.vb), which checks and installs it.
    ''' </summary>
    Public Class UpdateDownloader

        Private Shared ReadOnly _folder As String = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "PisoNet", "update")

        Private ReadOnly _api As ApiService
        Private ReadOnly _session As SessionManager
        Private _busy As Integer = 0
        Private _notBefore As DateTime = DateTime.MinValue

        Public Sub New(api As ApiService, session As SessionManager)
            _api = api
            _session = session
        End Sub

        ''' <summary>Raised by every heartbeat that offers an update; runs once at a time.</summary>
        Public Async Sub OnOffered(version As String)
            If DateTime.UtcNow < _notBefore Then Return
            If Interlocked.Exchange(_busy, 1) = 1 Then Return
            Try
                DiagnosticLog.Write($"Update: downloading client {version}")
                Directory.CreateDirectory(_folder)
                Await _api.DownloadFileAsync("/api/pc/update/manifest", Path.Combine(_folder, "manifest.json"))
                Await _api.DownloadFileAsync("/api/pc/update/setup", Path.Combine(_folder, "setup.exe"))

                ' Someone may have paid while it downloaded: never interrupt them.
                If _session.IsLocked AndAlso _session.OfferedUpdate = version Then
                    File.WriteAllText(Path.Combine(_folder, "ready"), version)
                    DiagnosticLog.Write("Update: handed to the watchdog service")
                    _notBefore = DateTime.UtcNow.AddMinutes(10)   ' the install restarts us long before this
                Else
                    DiagnosticLog.Write("Update: PC is in use now, trying again later")
                End If
            Catch ex As Exception
                DiagnosticLog.Write($"Update: {ex.GetType().Name}: {ex.Message}")
                _notBefore = DateTime.UtcNow.AddMinutes(1)
            Finally
                Interlocked.Exchange(_busy, 0)
            End Try
        End Sub

    End Class

End Namespace
