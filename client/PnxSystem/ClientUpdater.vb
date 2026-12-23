Imports System.Diagnostics
Imports System.IO
Imports System.Reflection
Imports System.Security.Cryptography
Imports System.Text
Imports System.Text.Json

''' <summary>
''' Installs a client update that PisoNetClient downloaded from the café server.
'''
''' This service runs as SYSTEM and the download folder is writable by the café user, so
''' nothing in it is trusted: the installer is first copied into the program folder (only
''' administrators can write there), and that copy must match a list signed with the
''' Pisonex release key and be newer than the installed version.
''' </summary>
Public Module ClientUpdater

    Private ReadOnly _inbox As String = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "PisoNet", "update")

    ''' <summary>Called on every watchdog tick, in service mode only.</summary>
    Public Sub InstallIfReady(log As Action(Of String))
        Dim ready = Path.Combine(_inbox, "ready")
        If Not File.Exists(ready) Then Return

        Dim folder = Path.Combine(AppContext.BaseDirectory, "update")
        Dim setup = Path.Combine(folder, "setup.exe")
        Try
            File.Delete(ready)          ' one try per download, whatever happens
            Directory.CreateDirectory(folder)
            File.Copy(Path.Combine(_inbox, "setup.exe"), setup, overwrite:=True)
            Dim manifest = File.ReadAllBytes(Path.Combine(_inbox, "manifest.json"))
            Dim version = Verify(manifest, setup, ReadPublicKey(), Assembly.GetExecutingAssembly().GetName().Version)

            log($"Installing client {version}.")
            ' The installer stops this service, replaces the files and starts it again.
            Process.Start(New ProcessStartInfo(setup,
                "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=""" & Path.Combine(folder, "setup.log") & """") With {
                .UseShellExecute = False, .CreateNoWindow = True})
        Catch ex As Exception
            log($"Client update refused: {ex.Message}")
            Try
                File.Delete(setup)
            Catch
            End Try
        End Try
    End Sub

    ''' <summary>Returns the version in the signed list, or throws when anything is wrong.</summary>
    Public Function Verify(manifest As Byte(), setupPath As String, publicKeyPem As String, installed As Version) As Version
        If String.IsNullOrWhiteSpace(publicKeyPem) Then Throw New InvalidDataException("this build has no update key")

        Dim payload As String
        Dim signature As Byte()
        Using doc = JsonDocument.Parse(manifest)
            payload = doc.RootElement.GetProperty("payload").GetString()
            signature = Convert.FromBase64String(doc.RootElement.GetProperty("signature").GetString())
        End Using
        Using key = ECDsa.Create()
            key.ImportFromPem(publicKeyPem)
            If Not key.VerifyData(Encoding.UTF8.GetBytes(payload), signature, HashAlgorithmName.SHA256,
                                  DSASignatureFormat.Rfc3279DerSequence) Then
                Throw New InvalidDataException("the list is not signed by Pisonex")
            End If
        End Using

        Using doc = JsonDocument.Parse(payload)
            Dim root = doc.RootElement
            If root.GetProperty("format").GetInt32() <> 1 Then Throw New InvalidDataException("unknown list format")
            Dim offered = Version.Parse(root.GetProperty("version").GetString())
            If FourParts(offered) <= FourParts(installed) Then
                Throw New InvalidDataException($"{offered} is not newer than {installed}")
            End If
            Dim expected = root.GetProperty("files").GetProperty("client").GetProperty("sha256").GetString()
            Using stream = File.OpenRead(setupPath)
                If Not Convert.ToHexString(SHA256.HashData(stream)).Equals(expected, StringComparison.OrdinalIgnoreCase) Then
                    Throw New InvalidDataException("the installer does not match the list")
                End If
            End Using
            Return offered
        End Using
    End Function

    ' 1.1.0 and 1.1.0.0 are the same version, but .NET ranks the shorter one lower.
    Private Function FourParts(v As Version) As Version
        Return New Version(v.Major, v.Minor, Math.Max(v.Build, 0), Math.Max(v.Revision, 0))
    End Function

    Private Function ReadPublicKey() As String
        Using stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("release_key.pem")
            If stream Is Nothing Then Return ""
            Using reader = New StreamReader(stream)
                Return reader.ReadToEnd()
            End Using
        End Using
    End Function

End Module
